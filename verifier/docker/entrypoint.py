#!/usr/bin/env python3
"""In-container entrypoint: copy /src into a writable tmpfs, compile, report JSON.

The container filesystem is read-only apart from /work and /tmp, and docker is
started with --network=none. This script is intentionally dependency-free so the
image only needs Python 3, elan and the Lean toolchain.

Safety properties enforced here, not in the caller:

* **No symbolic links.** The source tree is scanned before copying; a symlink could
  point at /etc/passwd or any other container file and `shutil.copytree` would
  dereference it. Any symlink aborts the run.
* **No toolchain drift.** When the repository pins a different Lean version than
  the one baked into the image, the run fails instead of silently compiling with
  the wrong kernel.
* **Mathlib build cache is preserved.** `.lake/packages` is mounted read-only at
  `/deps/packages` by the launcher and linked into the work tree, so
  `--network=none` compilation never needs to rebuild Mathlib, while only the
  repository's own build output is regenerated.
* **Kernel axiom audit.** For every declaration passed in
  `ROSETTALEAN_AXIOM_TARGETS` a `#print axioms` probe is appended and must report
  a subset of {propext, Classical.choice, Quot.sound}.
* **Sorry detection.** Any "declaration uses 'sorry'" warning fails the run even
  when the compiler exits zero.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
IGNORE = shutil.ignore_patterns(".git", ".lake/packages")
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
SORRY_WARNING_RE = re.compile(r"declaration uses 'sorry'")
AXIOM_DEPENDS_RE = re.compile(r"'(?P<name>[^']+)' depends on axioms: \[(?P<axioms>[^\]]*)\]")
AXIOM_NONE_RE = re.compile(r"'(?P<name>[^']+)' does not depend on any axioms")
VERSION_RE = re.compile(r"version (\d+\.\d+\.\d+)")


def _emit(report: dict) -> None:
    print(REPORT_BEGIN)
    print(json.dumps(report, indent=2))
    print(REPORT_END)


def _toolchain_file() -> str | None:
    path = "/src/lean-toolchain"
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip() or None


def _expected_version(declaration: str | None) -> str | None:
    if not declaration:
        return None
    match = re.search(r"v(\d+\.\d+\.\d+)", declaration)
    return match.group(1) if match else None


def _installed_version() -> str | None:
    try:
        proc = subprocess.run(
            ["lean", "--version"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = VERSION_RE.search(proc.stdout or "")
    return match.group(1) if match else None


def _find_symlink(root: str) -> str | None:
    for base, dirs, files in os.walk(root):
        if base == root:
            dirs[:] = [entry for entry in dirs if entry != ".git"]
        for name in list(dirs) + list(files):
            path = os.path.join(base, name)
            if os.path.islink(path):
                return os.path.relpath(path, root)
    return None


def _prepare_packages(workdir: str) -> list[str]:
    """Expose the read-only Mathlib cache inside the work tree and build LEAN_PATH."""
    extra_paths: list[str] = []
    packages_src = "/deps/packages"
    search_roots = []
    lake_dir = os.path.join(workdir, ".lake")
    if os.path.isdir(packages_src):
        os.makedirs(lake_dir, exist_ok=True)
        link = os.path.join(lake_dir, "packages")
        if not os.path.exists(link):
            os.symlink(packages_src, link)
        search_roots.append(packages_src)
    build_lib = os.path.join(workdir, ".lake", "build", "lib")
    if os.path.isdir(build_lib):
        extra_paths.append(build_lib)
    for package_root in search_roots:
        for name in sorted(os.listdir(package_root)):
            lib = os.path.join(package_root, name, ".lake", "build", "lib")
            if os.path.isdir(lib):
                extra_paths.append(lib)
    search_roots.append(os.path.join(workdir, ".lake", "packages"))
    for package_root in search_roots[1:]:
        if not os.path.isdir(package_root):
            continue
        for name in sorted(os.listdir(package_root)):
            lib = os.path.join(package_root, name, ".lake", "build", "lib")
            if os.path.isdir(lib):
                extra_paths.append(lib)
    return extra_paths


def _build_axiom_check(workdir: str, relative: str, declarations: list[str]) -> tuple[str, str] | None:
    source_path = os.path.join(workdir, relative)
    if not os.path.isfile(source_path):
        return None
    with open(source_path, "r", encoding="utf-8", errors="replace") as handle:
        source = handle.read()
    body = source.rstrip("\n") + "\n"
    for declaration in declarations:
        body += f"#print axioms {declaration}\n"
    name = "RosettaLeanAxiomCheck_" + str(abs(hash(relative)) % 10**8) + ".lean"
    target = os.path.join(workdir, name)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(body)
    return name, target


def _parse_axioms(output: str, declarations: list[str]) -> tuple[list[dict], list[str]]:
    found: dict[str, list[str]] = {}
    for match in AXIOM_DEPENDS_RE.finditer(output):
        found[match.group("name")] = [
            axiom.strip() for axiom in match.group("axioms").split(",") if axiom.strip()
        ]
    for match in AXIOM_NONE_RE.finditer(output):
        found[match.group("name")] = []
    entries: list[dict] = []
    problems: list[str] = []
    for declaration in declarations:
        short = declaration.split(".")[-1]
        axioms = None
        for name, values in found.items():
            if name == declaration or name.split(".")[-1] == short:
                axioms = values
                break
        if axioms is None:
            problems.append(f"no #print axioms result for {declaration!r}")
            entries.append({"file": None, "declaration": declaration, "axioms": [], "ok": False, "raw": "missing result"})
            continue
        unexpected = sorted(set(axioms) - ALLOWED_AXIOMS)
        entries.append(
            {
                "file": None,
                "declaration": declaration,
                "axioms": axioms,
                "ok": not unexpected,
                "unexpected": unexpected,
                "raw": "depends on axioms: [" + ", ".join(axioms) + "]" if axioms else "does not depend on any axioms",
            }
        )
        if unexpected:
            problems.append(f"declaration {declaration!r} depends on forbidden axiom(s): {', '.join(unexpected)}")
    return entries, problems


def _run_lake(workdir: str, argv: list[str], env: dict, timeout: float) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            argv,
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "duration_s": round(time.time() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return {"exit_code": None, "stdout": out, "stderr": err + "\nTIMEOUT", "duration_s": round(time.time() - started, 3)}
    except OSError as exc:
        return {"exit_code": None, "stdout": "", "stderr": f"failed to start lake: {exc}", "duration_s": 0}


def main(argv: list[str]) -> int:
    files = [arg for arg in argv[1:] if arg]
    timeout = float(os.environ.get("ROSETTALEAN_LEAN_TIMEOUT", "900"))
    toolchain = _toolchain_file()
    expected = _expected_version(toolchain)
    installed = _installed_version()
    started = time.time()

    def fail(error: str, **extra) -> int:
        report = {
            "ok": False,
            "error": error,
            "toolchain": toolchain,
            "installed_toolchain": installed,
            "results": [],
            "axiom_results": [],
            "axiom_problems": [],
            "sorry_warnings": [],
            "duration_s": round(time.time() - started, 3),
        }
        report.update(extra)
        _emit(report)
        return 1

    if expected and installed and expected != installed:
        return fail(
            f"toolchain mismatch: repository pins Lean {expected} but the sandbox image provides {installed}; "
            "rebuild the verifier image with --build-arg LEAN_TOOLCHAIN=$(cat lean-toolchain)"
        )
    if expected is None:
        return fail("repository has no lean-toolchain pin; refusing to compile with an unpinned kernel")

    symlink = _find_symlink("/src")
    if symlink:
        return fail(f"repository contains a symbolic link ({symlink}); sandbox refuses to follow it", symlink=symlink)

    workdir = "/work/repo"
    shutil.rmtree(workdir, ignore_errors=True)
    try:
        shutil.copytree("/src", workdir, symlinks=False, ignore=IGNORE, dirs_exist_ok=True)
    except OSError as exc:
        return fail(f"copy failed: {exc}")

    extra_path = _prepare_packages(workdir)
    env = {
        "PATH": os.environ.get("PATH", "/opt/elan/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/tmp",
        "ELAN_HOME": os.environ.get("ELAN_HOME", "/opt/elan"),
        "LEAN_ABORT_ON_PANIC": "1",
        "LEAN_NUM_THREADS": "1",
    }
    if extra_path:
        env["LEAN_PATH"] = ":".join(extra_path)

    results = []
    ok = True
    for rel in files:
        result = _run_lake(workdir, ["lake", "env", "lean", rel], env, timeout)
        result["file"] = rel
        results.append(result)
        ok = ok and result["exit_code"] == 0

    sorry_warnings = []
    for result in results:
        for line in (result["stdout"] + "\n" + result["stderr"]).splitlines():
            if SORRY_WARNING_RE.search(line.strip()):
                sorry_warnings.append(line.strip())
    if sorry_warnings:
        ok = False

    raw_targets = os.environ.get("ROSETTALEAN_AXIOM_TARGETS", "")
    axiom_results: list[dict] = []
    axiom_problems: list[str] = []
    try:
        targets = json.loads(raw_targets) if raw_targets else {}
    except json.JSONDecodeError:
        targets = {}
        axiom_problems.append("ROSETTALEAN_AXIOM_TARGETS is not valid JSON")
    for relative, declarations in targets.items():
        if not declarations:
            continue
        check = _build_axiom_check(workdir, relative, list(declarations))
        if check is None:
            axiom_problems.append(f"axiom audit target {relative!r} is missing")
            continue
        check_name, check_path = check
        result = _run_lake(workdir, ["lake", "env", "lean", check_name], env, timeout)
        try:
            os.unlink(check_path)
        except OSError:
            pass
        output = result["stdout"] + "\n" + result["stderr"]
        entries, problems = _parse_axioms(output, list(declarations))
        for entry in entries:
            entry["file"] = relative
        axiom_results.extend(entries)
        for problem in problems:
            axiom_problems.append(f"{relative}: {problem}")
        for line in output.splitlines():
            if SORRY_WARNING_RE.search(line.strip()):
                sorry_warnings.append(line.strip())
    if sorry_warnings or axiom_problems:
        ok = False

    _emit(
        {
            "ok": ok,
            "toolchain": toolchain,
            "installed_toolchain": installed,
            "results": results,
            "axiom_results": axiom_results,
            "axiom_problems": axiom_problems,
            "sorry_warnings": sorry_warnings,
            "duration_s": round(time.time() - started, 3),
        }
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
