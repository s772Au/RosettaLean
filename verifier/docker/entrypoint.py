#!/usr/bin/env python3
"""In-container entrypoint: copy /src into a writable tmpfs, compile or extract.

Modes (ROSETTALEAN_MODE):

* `compile` (default) - compile the Lean files passed as argv, run the
  `#print axioms` audit and emit a JSON report.
* `extract` - run pre-written probe modules (ROSETTALEAN_PROBES, JSON list of
  repository-relative paths) that invoke `#rosettalean_dag` /
  `#rosettalean_tree` / `#rosettalean_type`; the probes write their JSON into
  the writable `/out` mount. `RosettaLeanMeta` is mounted read-only at
  `/deps/lean_meta`.

Safety properties enforced here, not in the caller:

* **No symbolic links.** A symlink can point anywhere; any link aborts the run.
* **No toolchain drift.** A repository pin that differs from the image toolchain
  fails instead of silently compiling with a different kernel.
* **No Mathlib copy explosion.** `.lake/packages` and `.lake/build` are not copied
  into the 2GB work tmpfs; they are mounted read-only by the launcher and exposed
  through `LEAN_PATH` instead.
* **Kernel axiom audit.** Each declaration gets an appended `#print axioms`
  probe; a non-zero probe exit code is a failure, and only the exact fully
  qualified declaration name is accepted (no short-name fallback).
* **Sorry detection.** Any "declaration uses 'sorry'" warning fails the run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import tomllib

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
SORRY_WARNING_RE = re.compile("declaration uses ['\"\x60]sorry['\"\x60]")
AXIOM_DEPENDS_RE = re.compile(r"'(?P<name>[^']+)' depends on axioms: \[(?P<axioms>[^\]]*)\]")
AXIOM_NONE_RE = re.compile(r"'(?P<name>[^']+)' does not depend on any axioms")
VERSION_RE = re.compile(r"version (\d+\.\d+\.\d+)")
PACKAGES_DIR = "/deps/packages"
BUILD_DIR = "/deps/build"
META_DIR = "/deps/lean_meta"
# RosettaLeanMeta is baked into the image for pure Docker deployments where the
# host has no lake; a read-only /deps/lean_meta mount takes precedence when present.
IMAGE_META_DIR = "/opt/rosettalean_meta/.lake/build/lib/lean"
OUT_DIR = "/out"
SRC_DIR = "/src"
WORKDIR = "/work/repo"
GIT_SAFE_DIRECTORY = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}


def _emit(report: dict) -> None:
    print(REPORT_BEGIN)
    print(json.dumps(report, indent=2))
    print(REPORT_END)


def _toolchain_file() -> str | None:
    path = os.path.join(SRC_DIR, "lean-toolchain")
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
    """Reject symlinks in the source tree, except official .lake cache internals.

    Mathlib/batteries ship harmless symlinks inside .lake/packages (for example
    batteries/docs/README.md -> ../README.md), and the official cache layout itself
    is mounted read-only rather than copied. Those entries never reach the
    writable work tree, so they are skipped. The source tree has a zero-symlink
    red line, and .lake itself or .lake/packages being a symlink is still rejected.
    """
    root_abs = os.path.abspath(root)
    lake_dir = os.path.join(root_abs, ".lake")
    if os.path.islink(lake_dir):
        return ".lake"
    packages_dir = os.path.join(lake_dir, "packages")
    if os.path.islink(packages_dir):
        return ".lake/packages"
    build_dir = os.path.join(lake_dir, "build")
    if os.path.islink(build_dir):
        return ".lake/build"
    skip_relative = {".git", ".lake/packages", ".lake/build"}
    for base, dirs, files in os.walk(root_abs):
        relative_base = os.path.relpath(base, root_abs).replace("\\", "/")
        kept: list[str] = []
        for entry in dirs:
            relative = (
                entry
                if relative_base == "."
                else relative_base.rstrip("/") + "/" + entry
            )
            if relative in skip_relative:
                continue
            kept.append(entry)
        dirs[:] = kept
        for name in kept + list(files):
            path = os.path.join(base, name)
            if os.path.islink(path):
                return os.path.relpath(path, root_abs)
    return None


def _ignore(dirpath: str, names: list[str]) -> list[str]:
    """Custom copytree ignore: never copy .git, .lake/packages or .lake/build.

    `shutil.ignore_patterns(".lake/packages")` does not work: fnmatch compares a
    single path component and a pattern with "/" never matches, which previously
    copied multi-gigabyte Mathlib caches into a 2GB tmpfs.
    """
    ignored: list[str] = []
    # Normalise independently of the host path separator so the same helper can be
    # unit-tested on Windows while the container runs Linux.
    normalized = dirpath.replace("\\", "/").rstrip("/")
    src_norm = SRC_DIR.replace("\\", "/").rstrip("/")
    if normalized == src_norm and ".git" in names:
        ignored.append(".git")
    if normalized == f"{src_norm}/.lake":
        for entry in ("packages", "build"):
            if entry in names:
                ignored.append(entry)
    return ignored


def _toolchain_bin_dir() -> str | None:
    """Direct path to the baked-in toolchain binaries.

    The elan shim tries to write toolchain/settings state under /opt/elan, which is
    read-only in the sandbox. Running the real `lean`/`lake` binaries from the
    installed toolchain avoids the shim entirely.
    """
    base = "/opt/elan/toolchains"
    if not os.path.isdir(base):
        return None
    for name in sorted(os.listdir(base)):
        candidate = os.path.join(base, name, "bin")
        if os.path.isdir(candidate) and os.path.isfile(os.path.join(candidate, "lake")):
            return candidate
    return None


IMPORT_RE = re.compile(
    r"(?m)^\s*(?:public\s+|meta\s+)?import\s+(?:all\s+)?([A-Za-z_«»][A-Za-z0-9_'«»]*(?:\.[A-Za-z_«»][A-Za-z0-9_'«»]*)*)"
)
MAX_COPY_BUILD_BYTES = 512 * 1024 * 1024


def _strip_lean_comments_and_strings(source: str) -> str:
    """Blank out comments and string literals while keeping newlines intact."""
    out: list[str] = []
    i = 0
    length = len(source)
    block_depth = 0
    while i < length:
        if block_depth > 0:
            if source[i : i + 2] == "/-":
                block_depth += 1
                out.append("  ")
                i += 2
            elif source[i : i + 2] == "-/":
                block_depth -= 1
                out.append("  ")
                i += 2
            else:
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            continue
        if source[i : i + 2] == "--":
            while i < length and source[i] != "\n":
                i += 1
            continue
        if source[i : i + 2] == "/-":
            block_depth = 1
            out.append("  ")
            i += 2
            continue
        if source[i] == '"':
            out.append(" ")
            i += 1
            while i < length:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            continue
        out.append(source[i])
        i += 1
    return "".join(out)


def _parse_imports(source: str) -> list[str]:
    """Return ordered, deduplicated Lean module names imported by *source*."""
    cleaned = _strip_lean_comments_and_strings(source)
    modules: list[str] = []
    seen: set[str] = set()
    for match in IMPORT_RE.finditer(cleaned):
        raw = match.group(1).replace("«", "").replace("»", "")
        if raw and raw not in seen:
            seen.add(raw)
            modules.append(raw)
    return modules


def _lake_src_dirs(workdir: str) -> list[str]:
    """Return repository-relative source directories configured by lakefile.toml."""
    dirs = ["."]
    lakefile = os.path.join(workdir, "lakefile.toml")
    if not os.path.isfile(lakefile):
        return dirs
    try:
        with open(lakefile, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return dirs
    candidates: list[str] = []
    top_src = data.get("srcDir")
    if isinstance(top_src, str) and top_src.strip():
        candidates.append(top_src.strip())
    for key in ("lean_lib", "lean_exe"):
        entries = data.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("srcDir"), str):
                    candidates.append(entry["srcDir"].strip())
    workdir_real = os.path.realpath(workdir)
    for item in candidates:
        norm = item.replace("\\", "/").strip("/") or "."
        resolved = os.path.realpath(os.path.join(workdir_real, norm))
        if resolved == workdir_real or resolved.startswith(workdir_real + os.sep):
            if norm not in dirs:
                dirs.append(norm)
    return dirs


def _resolve_local_module(workdir: str, module: str, src_dirs: list[str]) -> str | None:
    """Resolve *module* to a local .lean file inside *workdir*, or None if external."""
    parts = [part for part in module.split(".") if part]
    if not parts or any(part in (".", "..") or "/" in part or "\\" in part for part in parts):
        return None
    workdir_real = os.path.realpath(workdir)
    for src_dir in src_dirs:
        base = workdir_real if src_dir == "." else os.path.realpath(os.path.join(workdir_real, src_dir))
        candidate = os.path.realpath(os.path.join(base, *parts) + ".lean")
        if candidate.startswith(workdir_real + os.sep) and os.path.isfile(candidate):
            return candidate
    return None


def _discover_local_imports(workdir: str, entry_files: list[str]) -> list[str]:
    """Transitive local project modules imported by *entry_files* in dependency order."""
    src_dirs = _lake_src_dirs(workdir)
    workdir_real = os.path.realpath(workdir)
    ordered: list[str] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit_module(module: str, file_path: str) -> None:
        if module in visited or module in visiting:
            return
        visiting.add(module)
        try:
            with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
                source = handle.read()
        except OSError:
            visiting.discard(module)
            return
        for dep in _parse_imports(source):
            dep_path = _resolve_local_module(workdir, dep, src_dirs)
            if dep_path is not None:
                visit_module(dep, dep_path)
        visiting.discard(module)
        visited.add(module)
        ordered.append(module)

    for rel in entry_files:
        path = os.path.realpath(os.path.join(workdir_real, rel))
        if not path.startswith(workdir_real + os.sep) or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                source = handle.read()
        except OSError:
            continue
        for dep in _parse_imports(source):
            dep_path = _resolve_local_module(workdir, dep, src_dirs)
            if dep_path is not None:
                visit_module(dep, dep_path)
    return ordered


def _lean_lib_paths(*, include_build_dir: bool = True) -> list[str]:
    """LEAN_PATH entries exposed by the read-only mounts (Lean 4.36 layout)."""
    paths: list[str] = []
    if include_build_dir:
        build_lib = os.path.join(BUILD_DIR, "lib", "lean")
        if os.path.isdir(build_lib):
            paths.append(build_lib)
    if os.path.isdir(PACKAGES_DIR):
        for name in sorted(os.listdir(PACKAGES_DIR)):
            lib = os.path.join(PACKAGES_DIR, name, ".lake", "build", "lib", "lean")
            if os.path.isdir(lib):
                paths.append(lib)
    if os.path.isdir(META_DIR):
        paths.append(META_DIR)
    elif os.path.isdir(IMAGE_META_DIR):
        paths.append(IMAGE_META_DIR)
    return paths


def _dir_size_and_safe(root: str, limit: int) -> tuple[int, bool]:
    total = 0
    for base, dirs, files in os.walk(root):
        for name in list(dirs) + list(files):
            path = os.path.join(base, name)
            if os.path.islink(path):
                return total, False
            if os.path.isfile(path):
                try:
                    total += os.path.getsize(path)
                except OSError:
                    return total, False
                if total > limit:
                    return total, True
    return total, True


def _copy_writable_tree(src: str, dst: str) -> None:
    shutil.copytree(src, dst, symlinks=False, copy_function=shutil.copyfile, dirs_exist_ok=True)
    for base, dirs, files in os.walk(dst):
        try:
            os.chmod(base, os.stat(base).st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass
        for name in files:
            path = os.path.join(base, name)
            try:
                os.chmod(path, os.stat(path).st_mode | stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass


def _prepare_packages(workdir: str, *, need_writable_build: bool = False) -> None:
    """Link the read-only package cache and prepare .lake/build inside *workdir*."""
    lake_dir = os.path.join(workdir, ".lake")
    if os.path.isdir(PACKAGES_DIR):
        os.makedirs(lake_dir, exist_ok=True)
        link = os.path.join(lake_dir, "packages")
        if not os.path.exists(link):
            os.symlink(PACKAGES_DIR, link)
    work_build = os.path.join(lake_dir, "build")
    if not need_writable_build:
        if os.path.isdir(BUILD_DIR):
            os.makedirs(lake_dir, exist_ok=True)
            if not os.path.exists(work_build):
                os.symlink(BUILD_DIR, work_build)
        return
    os.makedirs(work_build, exist_ok=True)
    if os.path.isdir(BUILD_DIR):
        total, safe = _dir_size_and_safe(BUILD_DIR, MAX_COPY_BUILD_BYTES)
        if safe and total <= MAX_COPY_BUILD_BYTES:
            _copy_writable_tree(BUILD_DIR, work_build)
        elif safe:
            build_lib = os.path.join(BUILD_DIR, "lib")
            if os.path.isdir(build_lib):
                lib_size, lib_safe = _dir_size_and_safe(build_lib, MAX_COPY_BUILD_BYTES)
                if lib_safe and lib_size <= MAX_COPY_BUILD_BYTES:
                    _copy_writable_tree(build_lib, os.path.join(work_build, "lib"))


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
    """Parse #print axioms output; a missing *exact* declaration is a failure."""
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
        axioms = found.get(declaration)
        if axioms is None:
            problems.append(f"no #print axioms result for {declaration!r} (exact full name required)")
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


def _scan_sorry(results: list[dict]) -> list[str]:
    warnings: list[str] = []
    for result in results:
        for line in (result.get("stdout", "") + "\n" + result.get("stderr", "")).splitlines():
            if SORRY_WARNING_RE.search(line.strip()):
                warnings.append(line.strip())
    return warnings


def _permission_hint(results: list[dict]) -> str:
    """Explain the concrete fix when the cache is unreadable by UID 1000."""
    output = "\n".join(
        str(item.get("stdout") or "") + "\n" + str(item.get("stderr") or "")
        for item in results
    )
    if ".olean" in output and ("Permission denied" in output or "permission denied" in output):
        quote = chr(96)
        return (
            "Lean cache .olean files are not readable by the sandbox user: run "
            + quote + "chmod -R a+rX .lake" + quote + " on the host checkout before invoking the sandbox"
        )
    return ""


def _emit_report(payload: dict) -> int:
    _emit(payload)
    return 0 if payload.get("ok") else 1


def main(argv: list[str]) -> int:
    mode = os.environ.get("ROSETTALEAN_MODE", "compile").strip().lower() or "compile"
    timeout = float(os.environ.get("ROSETTALEAN_LEAN_TIMEOUT", "900"))
    toolchain = _toolchain_file()
    expected = _expected_version(toolchain)
    installed = _installed_version()
    started = time.time()
    probe_files = [arg for arg in argv[1:] if arg]
    probe_list: list[str] = []
    if mode == "extract":
        raw_probes = os.environ.get("ROSETTALEAN_PROBES", "[]")
        try:
            probe_list = [str(item) for item in json.loads(raw_probes)]
        except json.JSONDecodeError:
            probe_list = []
            mode = "invalid"

    def fail(error: str, **extra) -> int:
        payload = {
            "ok": False,
            "error": error,
            "mode": mode,
            "toolchain": toolchain,
            "installed_toolchain": installed,
            "results": [],
            "probes": [],
            "axiom_results": [],
            "axiom_problems": [],
            "sorry_warnings": [],
            "duration_s": round(time.time() - started, 3),
        }
        payload.update(extra)
        return _emit_report(payload)

    if mode not in ("compile", "extract"):
        return fail(f"unsupported extraction mode {mode!r}")
    if expected and installed and expected != installed:
        return fail(
            f"toolchain mismatch: repository pins Lean {expected} but the sandbox image provides {installed}; "
            "rebuild the verifier image with --build-arg LEAN_TOOLCHAIN=$(cat lean-toolchain)"
        )
    if expected is None:
        return fail("repository has no lean-toolchain pin; refusing to compile with an unpinned kernel")

    symlink = _find_symlink(SRC_DIR)
    if symlink:
        return fail(f"repository contains a symbolic link ({symlink}); sandbox refuses to follow it", symlink=symlink)

    workdir = WORKDIR
    shutil.rmtree(workdir, ignore_errors=True)
    try:
        shutil.copytree(SRC_DIR, workdir, symlinks=False, ignore=_ignore, dirs_exist_ok=True)
    except OSError as exc:
        return fail(f"copy failed: {exc}")

    target_entries = probe_list if mode == "extract" else probe_files
    local_imports = _discover_local_imports(workdir, target_entries)
    _prepare_packages(workdir, need_writable_build=bool(local_imports))

    default_path = os.environ.get("PATH", "/opt/elan/bin:/usr/local/bin:/usr/bin:/bin")
    toolchain_bin = _toolchain_bin_dir()
    env = {
        "PATH": (toolchain_bin + ":" + default_path) if toolchain_bin else default_path,
        "HOME": "/tmp",
        "ELAN_HOME": os.environ.get("ELAN_HOME", "/opt/elan"),
        "LEAN_ABORT_ON_PANIC": "1",
        "LEAN_NUM_THREADS": "1",
        **GIT_SAFE_DIRECTORY,
    }
    extra_path = _lean_lib_paths(include_build_dir=not bool(local_imports))
    if extra_path:
        env["LEAN_PATH"] = ":".join(extra_path)

    deadline = time.monotonic() + timeout

    def _remaining_timeout() -> float:
        return max(10.0, deadline - time.monotonic())

    def build_imports() -> dict:
        """Compile only repository modules. Lake build may refresh read-only
        dependency traces on a cold runner even with all package oleans present.
        Keep Lake's environment and write local oleans into the work tmpfs.
        """
        src_dirs = _lake_src_dirs(workdir)
        lib = os.path.join(workdir, ".lake", "build", "lib", "lean")
        os.makedirs(lib, exist_ok=True)
        env["LEAN_PATH"] = os.pathsep.join(filter(None, [lib, env.get("LEAN_PATH")]))
        combined = {"stdout": "", "stderr": "", "exit_code": 0, "duration_s": 0.0}
        for module in local_imports:
            source = _resolve_local_module(workdir, module, src_dirs)
            if source is None:
                combined["stderr"] += f"missing local import {module}\n"
                combined["exit_code"] = 1
                break
            parts = module.split(".")
            root = source
            for _ in parts:
                root = os.path.dirname(root)
            output = os.path.join(lib, *parts) + ".olean"
            os.makedirs(os.path.dirname(output), exist_ok=True)
            command = ["lake", "env", "lean", "-R", root, "-o", output, source]
            result = _run_lake(workdir, command, env, _remaining_timeout())
            for key in ("stdout", "stderr"):
                combined[key] += result[key] + "\n"
            combined["duration_s"] += result["duration_s"]
            if result["exit_code"] != 0:
                combined["exit_code"] = result["exit_code"]
                break
        combined["file"] = "project imports: " + " ".join(local_imports)
        return combined

    if mode == "extract":
        results = []
        ok = True
        allow_sorry = os.environ.get("ROSETTALEAN_ALLOW_SORRY_EXTRACT") == "1"
        build_sorry_warnings: list[str] = []
        if local_imports:
            build_res = build_imports()
            build_sorry_warnings = _scan_sorry([build_res])
            if build_res["exit_code"] != 0 or (build_sorry_warnings and not allow_sorry):
                results.append(build_res)
            if build_res["exit_code"] != 0:
                ok = False
        if ok:
            for rel in probe_list:
                probe_path = os.path.join(workdir, rel)
                if not os.path.isfile(probe_path):
                    ok = False
                    results.append({"file": rel, "exit_code": None, "stdout": "", "stderr": "probe file missing", "duration_s": 0})
                    continue
                result = _run_lake(workdir, ["lake", "env", "lean", rel], env, _remaining_timeout())
                result["file"] = rel
                results.append(result)
                ok = ok and result["exit_code"] == 0
        sorry_warnings = list(dict.fromkeys(build_sorry_warnings + _scan_sorry(results)))
        # A kernel-type probe must elaborate an open_sorry base signature; the
        # resulting type JSON is still parsed by the caller, while head-side sorry
        # is rejected by preflight/compile/axiom audit. DAG probes never set this.
        if sorry_warnings and not allow_sorry:
            ok = False
        outputs_available = os.path.isdir(OUT_DIR) and os.listdir(OUT_DIR)
        if not outputs_available:
            ok = False
        if allow_sorry and outputs_available:
            type_outputs = [
                name for name in os.listdir(OUT_DIR) if name.startswith("type_") and name.endswith(".json")
            ]
            if not type_outputs:
                ok = False
        return _emit_report(
            {
                "ok": ok,
                "mode": mode,
                "toolchain": toolchain,
                "installed_toolchain": installed,
                "results": results,
                "probes": probe_list,
                "axiom_results": [],
                "axiom_problems": [] if outputs_available else ["probe produced no output artifact"],
                "sorry_warnings": sorry_warnings,
                "permission_hint": _permission_hint(results),
                "duration_s": round(time.time() - started, 3),
            }
        )

    files = probe_files
    results = []
    ok = True
    build_ok = True
    build_sorry_warnings = []
    if local_imports:
        build_res = build_imports()
        build_sorry_warnings = _scan_sorry([build_res])
        if build_res["exit_code"] != 0 or build_sorry_warnings:
            results.append(build_res)
        if build_res["exit_code"] != 0:
            ok = False
            build_ok = False
    if build_ok:
        for rel in files:
            result = _run_lake(workdir, ["lake", "env", "lean", rel], env, _remaining_timeout())
            result["file"] = rel
            results.append(result)
            ok = ok and result["exit_code"] == 0
    sorry_warnings = list(dict.fromkeys(build_sorry_warnings + _scan_sorry(results)))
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
    if not build_ok and targets:
        axiom_problems.append("imported project modules failed to build; axiom audit skipped")
    for relative, declarations in (targets.items() if build_ok else ()):
        if not declarations:
            continue
        check = _build_axiom_check(workdir, relative, list(declarations))
        if check is None:
            axiom_problems.append(f"axiom audit target {relative!r} is missing")
            continue
        check_name, check_path = check
        result = _run_lake(workdir, ["lake", "env", "lean", check_name], env, _remaining_timeout())
        try:
            os.unlink(check_path)
        except OSError:
            pass
        output = result["stdout"] + "\n" + result["stderr"]
        if result["exit_code"] != 0:
            axiom_problems.append(
                f"{relative}: #print axioms probe exited with {result['exit_code']}: "
                + (result["stderr"] or result["stdout"])[-1500:]
            )
            for line in output.splitlines():
                if SORRY_WARNING_RE.search(line.strip()):
                    sorry_warnings.append(line.strip())
            continue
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

    return _emit_report(
        {
            "ok": ok,
            "mode": mode,
            "toolchain": toolchain,
            "installed_toolchain": installed,
            "results": results,
            "probes": [],
            "axiom_results": axiom_results,
            "axiom_problems": axiom_problems,
            "sorry_warnings": sorry_warnings,
            "permission_hint": _permission_hint(results),
            "duration_s": round(time.time() - started, 3),
        }
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv))
