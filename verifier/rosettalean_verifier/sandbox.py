"""Network-denied, resource-bounded Lean compilation.

Two backends implement the same :class:`Compiler` interface:

* :class:`DockerSandbox` - the authoritative backend. Runs the repository through
  the verifier image with `--network=none`, read-only source mounts, tmpfs work
  directory and hard memory/CPU/PID limits.
* :class:`LocalSandbox` - a developer convenience backend that shells out to
  `lake env lean` on the host. It is *not* network-isolated; results carry
  `network_enforced=False` and CI refuses to accept it as admission evidence.

Neither backend reports success for `returncode == 0` alone. A compile result is
only accepted when:

1. every target file exits zero **and** the transcript contains no
   "declaration uses 'sorry'" warning (a `sorry` hidden below a macro or inside a
   helper still makes the theorem unproved);
2. every requested declaration passes the **kernel axiom audit**: `#print axioms`
   is appended to a copy of each source file and the reported axiom set must be a
   subset of `{propext, Classical.choice, Quot.sound}`. `sorryAx`,
   `Lean.ofReduceBool`, `Lean.trustCompiler` and any user axiom are rejected.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
DIAGNOSTIC_RE = re.compile(r"^([^:\n]+):(\d+):(\d+): (error|warning|info): (.*)$")
SORRY_WARNING_RE = re.compile("declaration uses ['\"\x60]sorry['\"\x60]")
AXIOM_DEPENDS_RE = re.compile(r"'(?P<name>[^']+)' depends on axioms: \[(?P<axioms>[^\]]*)\]")
AXIOM_NONE_RE = re.compile(r"'(?P<name>[^']+)' does not depend on any axioms")
ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})


class SandboxError(RuntimeError):
    """Base class for sandbox failures."""


class SandboxUnavailable(SandboxError):
    """Raised when the requested backend cannot run on this machine."""


@dataclass(frozen=True)
class Diagnostic:
    file: str
    line: int
    column: int
    severity: str
    message: str

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "severity": self.severity,
            "message": self.message,
        }

    def render(self) -> str:
        return f"{self.file}:{self.line}:{self.column}: {self.severity}: {self.message}"


def parse_sorry_warnings(output: str) -> list[str]:
    """Return the "declaration uses 'sorry'" warnings present in a transcript."""
    warnings: list[str] = []
    for line in output.splitlines():
        stripped = line.strip()
        if SORRY_WARNING_RE.search(stripped):
            warnings.append(stripped)
        elif "sorryAx" in stripped and "error" in stripped:
            warnings.append(stripped)
    return warnings


def parse_axiom_output(output: str, declarations: Sequence[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse `#print axioms` output into per-declaration audit entries.

    Returns (entries, problems). A declaration with no parseable output is a
    problem: the audit fails closed rather than assuming it is clean.
    """
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    text = output
    found: dict[str, list[str]] = {}
    for match in AXIOM_DEPENDS_RE.finditer(text):
        found[match.group("name")] = [
            axiom.strip() for axiom in match.group("axioms").split(",") if axiom.strip()
        ]
    for match in AXIOM_NONE_RE.finditer(text):
        found[match.group("name")] = []
    for declaration in declarations:
        short = declaration.split(".")[-1]
        axioms = None
        for name, values in found.items():
            if name == declaration or name.split(".")[-1] == short and "." not in name:
                axioms = values
                break
        if axioms is None:
            for name, values in found.items():
                if name.split(".")[-1] == short:
                    axioms = values
                    break
        if axioms is None:
            problems.append(f"no #print axioms result for {declaration!r}")
            entries.append({"declaration": declaration, "axioms": [], "ok": False, "raw": "missing result"})
            continue
        unexpected = sorted(set(axioms) - ALLOWED_AXIOMS)
        ok = not unexpected
        entries.append(
            {
                "declaration": declaration,
                "axioms": axioms,
                "ok": ok,
                "unexpected": unexpected,
                "raw": "depends on axioms: [" + ", ".join(axioms) + "]" if axioms else "does not depend on any axioms",
            }
        )
        if not ok:
            problems.append(
                f"declaration {declaration!r} depends on forbidden axiom(s): {', '.join(unexpected)}"
            )
    return entries, problems


@dataclass
class CompileResult:
    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    duration_s: float
    diagnostics: list[Diagnostic] = field(default_factory=list)
    backend: str = "none"
    network_enforced: bool = False
    timed_out: bool = False
    commands: list[list[str]] = field(default_factory=list)
    sorry_warnings: list[str] = field(default_factory=list)
    axiom_audit: list[dict[str, Any]] = field(default_factory=list)
    failed_checks: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[Diagnostic]:
        return [diagnostic for diagnostic in self.diagnostics if diagnostic.severity == "error"]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_s": round(self.duration_s, 3),
            "diagnostics": [diagnostic.to_dict() for diagnostic in self.diagnostics],
            "backend": self.backend,
            "network_enforced": self.network_enforced,
            "timed_out": self.timed_out,
            "commands": self.commands,
            "sorry_warnings": list(self.sorry_warnings),
            "axiom_audit": list(self.axiom_audit),
            "failed_checks": list(self.failed_checks),
        }

    def render(self) -> str:
        lines: list[str] = []
        if self.sorry_warnings:
            lines.append("sorry warning: " + "; ".join(self.sorry_warnings[:3]))
        for entry in self.axiom_audit:
            if not entry.get("ok"):
                lines.append(
                    f"axiom audit failed for {entry.get('declaration')}: {entry.get('raw')}"
                )
        for diagnostic in self.diagnostics:
            lines.append(diagnostic.render())
        if lines:
            return "\n".join(lines)
        if self.ok:
            return f"kernel check passed ({self.backend}, {self.duration_s:.1f}s)"
        return self.stderr or self.stdout or "compilation failed"


def build_axiom_check_source(source: str, declarations: Sequence[str]) -> str:
    """Create a copy of the source with `#print axioms` appended for each target."""
    lines = [source.rstrip("\n")]
    for declaration in declarations:
        lines.append(f"#print axioms {declaration}")
    return "\n".join(lines) + "\n"


def axiom_targets_for_sources(sources: Mapping[str, str]) -> dict[str, list[str]]:
    """Derive the declarations to audit from changed Lean sources.

    The audit covers every declaration kind that can carry an axiom dependency in
    the compiled environment (theorem/lemma/def/abbrev/instance/axiom/opaque), not
    just theorems: red-team P1 showed that a `def bad : False := by sorry` with the
    sorry warning suppressed slipped through a theorem-only audit.
    """
    from .signature import audit_declarations

    targets: dict[str, list[str]] = {}
    for path, source in sources.items():
        declarations = [decl.name for decl in audit_declarations(source)]
        if declarations:
            targets[path] = declarations
    return targets


def auditable_declaration_count(source: str) -> int:
    """Number of declarations the kernel audit is expected to cover for *source*."""
    from .signature import audit_declarations

    return len(audit_declarations(source))


def check_name_for(path: str) -> str:
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
    return f"RosettaLeanAxiomCheck_{digest}.lean"


# ---------------------------------------------------------------------------
# Backend selection protocol
# ---------------------------------------------------------------------------


class Compiler(Protocol):
    """Anything that can compile Lean files and report kernel-check results."""

    @property
    def network_enforced(self) -> bool:  # pragma: no cover - protocol
        ...

    def available(self) -> bool:  # pragma: no cover - protocol
        ...

    def compile(
        self,
        repo_root: str | Path,
        files: Sequence[str],
        *,
        timeout: float | None = None,
        axiom_targets: Mapping[str, Sequence[str]] | None = None,
    ) -> CompileResult:
        ...


@dataclass
class SandboxConfig:
    image: str = "rosettalean/verifier:0.1.0"
    memory_limit: str = "8g"
    cpu_limit: float = 2.0
    pids_limit: int = 256
    timeout_seconds: int = 900
    docker_bin: str = "docker"
    user: str = "1000:1000"
    work_size: str = "2g"
    tmp_size: str = "512m"
    packages_mount: str = "/deps/packages"

    @classmethod
    def from_manifest(cls, manifest) -> "SandboxConfig":
        settings = manifest.verifier_settings
        return cls(
            image=str(settings.get("docker_image", cls.image)),
            memory_limit=str(settings.get("memory_limit", cls.memory_limit)),
            cpu_limit=float(settings.get("cpu_limit", cls.cpu_limit)),
            pids_limit=int(settings.get("pids_limit", cls.pids_limit)),
            timeout_seconds=int(settings.get("compile_timeout_seconds", cls.timeout_seconds)),
        )


def _segments_to_audit(declarations: Sequence[str]) -> list[str]:
    cleaned = [declaration.strip() for declaration in declarations if declaration.strip()]
    return list(dict.fromkeys(cleaned))


def _finalise_result(
    result: CompileResult,
    *,
    sorry_warnings: list[str],
    axiom_entries: list[dict[str, Any]],
    axiom_problems: list[str],
) -> CompileResult:
    result.sorry_warnings = list(sorry_warnings)
    result.axiom_audit = list(axiom_entries)
    if sorry_warnings:
        result.ok = False
        result.failed_checks.append("sorry_warning")
        result.diagnostics.append(
            Diagnostic(
                file=axiom_entries[0]["declaration"] if axiom_entries else "<sorry>",
                line=0,
                column=0,
                severity="error",
                message="declaration uses 'sorry': " + sorry_warnings[0][:200],
            )
        )
    if axiom_problems:
        result.ok = False
        result.failed_checks.append("axiom_audit")
        for problem in axiom_problems:
            result.diagnostics.append(
                Diagnostic(file="<axiom-audit>", line=0, column=0, severity="error", message=problem)
            )
    return result


def _local_axiom_audit(
    repo_root: Path,
    targets: Mapping[str, Sequence[str]],
    *,
    timeout: float,
    lake_bin: str,
    env: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str], list[Diagnostic], list[list[str]]]:
    """Run `#print axioms` checks for each target inside the host checkout."""
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    diagnostics: list[Diagnostic] = []
    commands: list[list[str]] = []
    for relative, declarations in targets.items():
        declarations = _segments_to_audit(declarations)
        if not declarations:
            continue
        source_path = repo_root / relative
        if not source_path.is_file():
            problems.append(f"axiom audit target {relative!r} is missing")
            continue
        check_name = check_name_for(relative)
        check_path = repo_root / check_name
        try:
            check_path.write_text(
                build_axiom_check_source(source_path.read_text(encoding="utf-8"), declarations),
                encoding="utf-8",
            )
            argv = [lake_bin, "env", "lean", check_name]
            commands.append(argv)
            process = subprocess.run(
                argv,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            problems.append(f"axiom audit timed out for {relative!r}")
            continue
        except OSError as exc:
            problems.append(f"axiom audit could not run: {exc}")
            continue
        finally:
            check_path.unlink(missing_ok=True)
        output = (process.stdout or "") + "\n" + (process.stderr or "")
        parsed, parse_problems = parse_axiom_output(output, declarations)
        for entry in parsed:
            entry["file"] = relative
        entries.extend(parsed)
        for problem in parse_problems:
            problems.append(f"{relative}: {problem}")
        for line in output.splitlines():
            match = DIAGNOSTIC_RE.match(line.strip())
            if match and match.group(4) == "error":
                diagnostics.append(
                    Diagnostic(
                        file=relative,
                        line=int(match.group(2)),
                        column=int(match.group(3)),
                        severity="error",
                        message=match.group(5),
                    )
                )
    return entries, problems, diagnostics, commands


def _clean_env() -> dict[str, str]:
    """A minimal environment: no API tokens, no proxy configuration leak."""
    keep = ("PATH", "HOME", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.setdefault("LEAN_ABORT_ON_PANIC", "1")
    env["LEAN_NUM_THREADS"] = "1"
    for key in (
        "ROSETTALEAN_GITHUB_TOKEN",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
    ):
        env.pop(key, None)
    return env


class LocalSandbox:
    """Developer backend: `lake env lean` on the host, no isolation."""

    def __init__(self, *, lake_bin: str = "lake", timeout_seconds: int = 900) -> None:
        self.lake_bin = lake_bin
        self.timeout_seconds = timeout_seconds
        self._available: bool | None = None

    @property
    def network_enforced(self) -> bool:
        return False

    def available(self) -> bool:
        if self._available is None:
            self._available = shutil.which(self.lake_bin) is not None
        return bool(self._available)

    def build_argv(self, repo_root: str | Path, files: Sequence[str]) -> list[str]:
        return [self.lake_bin, "env", "lean", *files]

    def compile(
        self,
        repo_root: str | Path,
        files: Sequence[str],
        *,
        timeout: float | None = None,
        axiom_targets: Mapping[str, Sequence[str]] | None = None,
    ) -> CompileResult:
        if not self.available():
            raise SandboxUnavailable(
                "lake is not installed; install the pinned Lean toolchain (elan toolchain install "
                "(cat lean-toolchain)) or use the Docker sandbox"
            )
        repo = Path(repo_root).resolve()
        env = _clean_env()
        started = time.monotonic()
        timeout_s = float(timeout if timeout is not None else self.timeout_seconds)
        argv = self.build_argv(repo, files)
        commands = [argv]
        try:
            process = subprocess.run(
                argv,
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=env,
            )
            stdout, stderr, code = process.stdout, process.stderr, process.returncode
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            code = None
            timed_out = True
        duration = time.monotonic() - started
        transcript = stderr + "\n" + stdout
        diagnostics = parse_diagnostics(transcript, default_file=files[0] if files else "<unknown>")
        sorry_warnings = parse_sorry_warnings(transcript)
        result = CompileResult(
            ok=(not timed_out and code == 0),
            exit_code=code,
            stdout=stdout,
            stderr=stderr,
            duration_s=duration,
            diagnostics=diagnostics,
            backend="local",
            network_enforced=False,
            timed_out=timed_out,
            commands=commands,
        )
        axiom_entries: list[dict[str, Any]] = []
        axiom_problems: list[str] = []
        if axiom_targets:
            audit_entries, audit_problems, audit_diagnostics, audit_commands = _local_axiom_audit(
                repo,
                axiom_targets,
                timeout=timeout_s,
                lake_bin=self.lake_bin,
                env=env,
            )
            axiom_entries = audit_entries
            axiom_problems = audit_problems
            diagnostics.extend(audit_diagnostics)
            commands.extend(audit_commands)
        return _finalise_result(
            result,
            sorry_warnings=sorry_warnings,
            axiom_entries=axiom_entries,
            axiom_problems=axiom_problems,
        )


def parse_diagnostics(output: str, *, default_file: str = "<unknown>") -> list[Diagnostic]:
    found: list[Diagnostic] = []
    for raw in output.splitlines():
        match = DIAGNOSTIC_RE.match(raw.strip())
        if match:
            found.append(
                Diagnostic(
                    file=match.group(1),
                    line=int(match.group(2)),
                    column=int(match.group(3)),
                    severity=match.group(4),
                    message=match.group(5),
                )
            )
            continue
        stripped = raw.strip()
        if stripped.startswith("error:") or stripped.startswith("error :"):
            found.append(
                Diagnostic(file=default_file, line=0, column=0, severity="error", message=stripped[len("error:"):].strip())
            )
    return found


@dataclass
class SandboxExtraction:
    """Result of an in-container probe run."""

    ok: bool
    report: dict[str, Any]
    outputs: dict[str, str]
    stdout: str
    stderr: str
    duration_s: float
    error: str | None = None
    commands: list[list[str]] = field(default_factory=list)


class DockerSandbox:
    """Authoritative sandbox: read-only mounts, no network, rlimits."""

    def __init__(self, config: SandboxConfig | None = None) -> None:
        self.config = config or SandboxConfig()
        self._available: bool | None = None

    @property
    def network_enforced(self) -> bool:
        return True

    def available(self) -> bool:
        if self._available is None:
            if not shutil.which(self.config.docker_bin):
                self._available = False
            else:
                try:
                    proc = subprocess.run(
                        [self.config.docker_bin, "version", "--format", "{{.Server.Version}}"],
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    self._available = proc.returncode == 0 and bool(proc.stdout.strip())
                except (OSError, subprocess.SubprocessError):
                    self._available = False
        return bool(self._available)

    def _sandbox_flags(self) -> list[str]:
        cfg = self.config
        flags = [
            "--network=none",
            f"--memory={cfg.memory_limit}",
            f"--memory-swap={cfg.memory_limit}",
            f"--cpus={cfg.cpu_limit}",
            f"--pids-limit={cfg.pids_limit}",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--user={cfg.user}",
            "--init",
            "-e",
            "HOME=/tmp",
            "-e",
            "LEAN_ABORT_ON_PANIC=1",
            "-e",
            "LEAN_NUM_THREADS=1",
            "-e",
            "GIT_CONFIG_COUNT=1",
            "-e",
            "GIT_CONFIG_KEY_0=safe.directory",
            "-e",
            "GIT_CONFIG_VALUE_0=*",
            f"--tmpfs=/tmp:rw,noexec,nosuid,size={cfg.tmp_size},mode=1777",
            f"--tmpfs=/work:rw,exec,nosuid,size={cfg.work_size},mode=1777",
        ]
        return flags

    def build_extract_argv(
        self,
        repo_root: str | Path,
        probes: Sequence[str],
        *,
        meta_lib_dir: str | Path | None = None,
        out_dir: str | Path,
        name: str | None = None,
        allow_sorry: bool = False,
        deps_root: str | Path | None = None,
    ) -> list[str]:
        """Return the docker argv for in-container extraction probes."""
        cfg = self.config
        repo = str(Path(repo_root).resolve())
        deps = str(Path(deps_root).resolve()) if deps_root is not None else repo
        meta_lib = str(Path(meta_lib_dir).resolve()) if meta_lib_dir is not None else ""
        out = str(Path(out_dir).resolve())
        argv = [self.config.docker_bin, "run", "--rm"]
        if name:
            argv += ["--name", name]
        argv += self._sandbox_flags()
        argv += [
            "-e",
            "ROSETTALEAN_MODE=extract",
            "-e",
            f"ROSETTALEAN_PROBES={json.dumps(list(probes), separators=(',', ':'))}",
        ]
        if allow_sorry:
            # Only the kernel-type probe may elaborate an open_sorry base
            # signature; this flag never relaxes head compilation or axiom audit.
            argv += ["-e", "ROSETTALEAN_ALLOW_SORRY_EXTRACT=1"]
        argv += [
            "-v",
            f"{repo}:/src:ro",
        ]
        if meta_lib:
            # A host checkout of RosettaLeanMeta takes precedence; otherwise the
            # entrypoint falls back to the library baked into the image.
            argv += ["-v", f"{meta_lib}:/deps/lean_meta:ro"]
        argv += ["-v", f"{out}:/out:rw"]
        packages = Path(deps) / ".lake" / "packages"
        if packages.is_dir():
            argv += ["-v", f"{packages}:/deps/packages:ro"]
        build = Path(deps) / ".lake" / "build"
        if build.is_dir():
            argv += ["-v", f"{build}:/deps/build:ro"]
        argv += [cfg.image]
        return argv

    def run_extraction(
        self,
        repo_root: str | Path,
        probes: Mapping[str, str],
        *,
        meta_lib_dir: str | Path | None = None,
        seed_outputs: Mapping[str, str] | None = None,
        allow_sorry: bool = False,
        timeout: float | None = None,
        deps_root: str | Path | None = None,
    ) -> "SandboxExtraction":
        """Run probe modules inside the network-disabled container.

        The probes are written into the host checkout (never executed there), the
        container copies the tree, elaborates the probes with the read-only
        RosettaLeanMeta library mounted at /deps/lean_meta, and the JSON artifacts
        land in a writable /out mount that is read back afterwards.
        """
        if not self.available():
            raise SandboxUnavailable(
                f"docker backend unavailable (binary={self.config.docker_bin!r}, image={self.config.image!r})"
            )
        repo = Path(repo_root).resolve()
        out_dir = Path(tempfile.mkdtemp(prefix="rosettalean-out-"))
        written: list[Path] = []
        try:
            for name, content in (seed_outputs or {}).items():
                target = out_dir / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            for relative, content in probes.items():
                target = repo / relative
                target.write_text(content, encoding="utf-8")
                try:
                    os.chmod(target, 0o644)
                except OSError:
                    pass
                written.append(target)
            try:
                os.chmod(out_dir, 0o777)
                for child in out_dir.iterdir():
                    os.chmod(child, 0o666)
            except OSError:
                pass
            argv = self.build_extract_argv(
                repo,
                list(probes),
                meta_lib_dir=meta_lib_dir,
                out_dir=out_dir,
                allow_sorry=allow_sorry,
                deps_root=deps_root,
            )
            started = time.monotonic()
            timeout_s = float(timeout if timeout is not None else self.config.timeout_seconds)
            returncode = 1
            timed_out = False
            try:
                proc = subprocess.run(
                    argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s
                )
                stdout, stderr, returncode = proc.stdout, proc.stderr, proc.returncode
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout or ""
                stderr = exc.stderr or ""
                if isinstance(stdout, bytes):
                    stdout = stdout.decode("utf-8", "replace")
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                timed_out = True
            duration = time.monotonic() - started
            report = _extract_report(stdout) or {}
            outputs: dict[str, str] = {}
            for child in sorted(out_dir.iterdir()):
                if child.is_file():
                    try:
                        outputs[child.name] = child.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
            ok = bool(report.get("ok")) and not timed_out and returncode == 0
            error = None
            if timed_out:
                error = f"extraction timed out after {timeout_s:g}s"
            elif not report:
                error = "sandbox produced no structured report"
            elif not report.get("ok"):
                error = str(report.get("error") or "probe execution failed")
            hint = str(report.get("permission_hint") or "") or _permission_hint(
                _probe_outputs(SandboxExtraction(ok=False, report=report, outputs=outputs, stdout=stdout, stderr=stderr, duration_s=duration, error=error))
            )
            if hint:
                error = ((error + "\n" if error else "") + hint).strip()
            return SandboxExtraction(
                ok=bool(ok),
                report=report,
                outputs=outputs,
                stdout=stdout,
                stderr=stderr,
                duration_s=duration,
                error=error,
                commands=[argv],
            )
        finally:
            for path in written:
                try:
                    path.unlink()
                except OSError:
                    pass
            shutil.rmtree(out_dir, ignore_errors=True)

    def kernel_type_signature(
        self,
        repo_root: str | Path,
        lean_file: str,
        source_text: str,
        lean_name: str,
        *,
        meta_lib_dir: str | Path | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Kernel-level elaborated type of a declaration, computed inside Docker."""
        digest = hashlib.sha256((str(lean_file) + lean_name + source_text).encode("utf-8")).hexdigest()[:12]
        probe_name = f"_RosettaLeanTypeProbe_{digest}.lean"
        out_name = f"type_{digest}.json"
        probe = (
            "import RosettaLeanMeta\n"
            + source_text.rstrip("\n")
            + "\n\n"
            + f'#rosettalean_type "{lean_name}" "/out/{out_name}"\n'
        )
        extraction = self.run_extraction(
            repo_root,
            {probe_name: probe},
            meta_lib_dir=meta_lib_dir,
            allow_sorry=True,
            timeout=timeout,
        )
        if not extraction.ok:
            raise SandboxError(
                "in-sandbox kernel type extraction failed: "
                + (extraction.error or "")
                + "\n"
                + _probe_outputs(extraction)[-3000:]
            )
        payload = extraction.outputs.get(out_name)
        if not payload:
            return None
        data = json.loads(payload)
        return data.get("type", data) if isinstance(data, dict) else None

    def extract_dag_tree(
        self,
        repo_root: str | Path,
        lean_file: str,
        source_text: str,
        lean_name: str,
        local_names: Sequence[str],
        *,
        meta_lib_dir: str | Path | None = None,
        timeout: float | None = None,
        deps_root: str | Path | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Extract #rosettalean_dag and #rosettalean_tree artifacts inside Docker."""
        digest = hashlib.sha256((str(lean_file) + lean_name + source_text).encode("utf-8")).hexdigest()[:12]
        probe_name = f"_RosettaLeanExtractProbe_{digest}.lean"
        dag_name = f"dag_{digest}.json"
        tree_name = f"tree_{digest}.json"
        locals_name = f"locals_{digest}.txt"
        probe = (
            "import RosettaLeanMeta\n"
            + source_text.rstrip("\n")
            + "\n\n"
            + f'#rosettalean_dag "{lean_name}" "/out/{dag_name}" "/out/{locals_name}"\n'
            + f'#rosettalean_tree "{lean_name}" "/out/{tree_name}"\n'
        )
        extraction = self.run_extraction(
            repo_root,
            {probe_name: probe},
            seed_outputs={locals_name: "\n".join(local_names) + "\n"},
            meta_lib_dir=meta_lib_dir,
            timeout=timeout,
            deps_root=deps_root,
        )
        if not extraction.ok:
            raise SandboxError(
                "in-sandbox DAG extraction failed: "
                + (extraction.error or "")
                + "\n"
                + _probe_outputs(extraction)[-3000:]
            )
        dag_text = extraction.outputs.get(dag_name)
        if not dag_text:
            raise SandboxError("in-sandbox DAG extraction produced no dag.json")
        dag = json.loads(dag_text)
        tree = None
        tree_text = extraction.outputs.get(tree_name)
        if tree_text:
            try:
                tree = json.loads(tree_text)
            except json.JSONDecodeError:
                tree = None
        return dag, tree

    def build_argv(
        self,
        repo_root: str | Path,
        files: Sequence[str],
        *,
        name: str | None = None,
        axiom_targets: Mapping[str, Sequence[str]] | None = None,
    ) -> list[str]:
        """Return the exact `docker run` argv (exposed for tests and dry-runs)."""
        cfg = self.config
        repo = str(Path(repo_root).resolve())
        env_json = ""
        if axiom_targets:
            env_json = json.dumps(
                {path: _segments_to_audit(declarations) for path, declarations in axiom_targets.items()},
                separators=(",", ":"),
            )
        base = ["docker", "run", "--rm"]
        if name:
            base += ["--name", name]
        base += [
            "--network=none",
            f"--memory={cfg.memory_limit}",
            f"--memory-swap={cfg.memory_limit}",
            f"--cpus={cfg.cpu_limit}",
            f"--pids-limit={cfg.pids_limit}",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--user={cfg.user}",
            "-e",
            "HOME=/tmp",
            "-e",
            "LEAN_ABORT_ON_PANIC=1",
            "-e",
            "LEAN_NUM_THREADS=1",
        ]
        if env_json:
            base += ["-e", f"ROSETTALEAN_AXIOM_TARGETS={env_json}"]
        packages = Path(repo) / ".lake" / "packages"
        if packages.is_dir():
            # Mount the restored Mathlib build cache read-only so the
            # network-disabled container never has to rebuild it.
            base += ["-v", f"{packages}:/deps/packages:ro"]
        build = Path(repo) / ".lake" / "build"
        if build.is_dir():
            # Repository-local oleans for imports; mounted instead of copied so
            # the 2GB work tmpfs cannot be exhausted by the build cache.
            base += ["-v", f"{build}:/deps/build:ro"]
        base += [
            "-e",
            "GIT_CONFIG_COUNT=1",
            "-e",
            "GIT_CONFIG_KEY_0=safe.directory",
            "-e",
            "GIT_CONFIG_VALUE_0=*",
            f"--tmpfs=/tmp:rw,noexec,nosuid,size={cfg.tmp_size},mode=1777",
            f"--tmpfs=/work:rw,exec,nosuid,size={cfg.work_size},mode=1777",
            "-v",
            f"{repo}:/src:ro",
            cfg.image,
        ]
        # The image declares the entrypoint itself; passing it again would become
        # argv[1] and the container would try to "compile" the Python script as Lean.
        base += list(files)
        return base

    def compile(
        self,
        repo_root: str | Path,
        files: Sequence[str],
        *,
        timeout: float | None = None,
        axiom_targets: Mapping[str, Sequence[str]] | None = None,
    ) -> CompileResult:
        if not self.available():
            raise SandboxUnavailable(
                f"docker backend unavailable (binary={self.config.docker_bin!r}, image={self.config.image!r})"
            )
        repo = Path(repo_root).resolve()
        for rel in files:
            if not (repo / rel).is_file():
                raise SandboxError(f"compile target not found in repository: {rel}")
        argv = self.build_argv(repo, files, axiom_targets=axiom_targets)
        started = time.monotonic()
        timeout_s = float(timeout if timeout is not None else self.config.timeout_seconds)
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s
            )
            stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            code = None
            timed_out = True
        duration = time.monotonic() - started
        report = _extract_report(stdout)
        if report is not None:
            inner_stdout = "\n".join(item.get("stdout", "") for item in report.get("results", []))
            inner_stderr = "\n".join(item.get("stderr", "") for item in report.get("results", []))
            diagnostics = parse_diagnostics(inner_stderr + "\n" + inner_stdout)
            sorry_warnings = list(report.get("sorry_warnings", [])) or parse_sorry_warnings(
                inner_stderr + "\n" + inner_stdout
            )
            axiom_entries = list(report.get("axiom_results", []))
            axiom_problems = list(report.get("axiom_problems", []))
            result = CompileResult(
                ok=bool(report.get("ok")) and not timed_out,
                exit_code=0 if report.get("ok") else (report.get("exit_code") or 1),
                stdout=inner_stdout,
                stderr=inner_stderr,
                duration_s=duration,
                diagnostics=diagnostics,
                backend="docker",
                network_enforced=True,
                timed_out=timed_out,
                commands=[argv],
            )
            if report.get("error"):
                result.failed_checks.append("sandbox_error")
                result.diagnostics.append(
                    Diagnostic(file="<sandbox>", line=0, column=0, severity="error", message=str(report["error"]))
                )
            hint = str(report.get("permission_hint") or "") or _permission_hint(inner_stderr + "\n" + inner_stdout)
            if hint:
                _attach_permission_hint(result, inner_stderr + "\n" + inner_stdout, hint)
            if report.get("symlink"):
                result.failed_checks.append("symlink")
                result.diagnostics.append(
                    Diagnostic(
                        file=str(report["symlink"]),
                        line=0,
                        column=0,
                        severity="error",
                        message="repository contains a symbolic link; sandbox refuses to copy it",
                    )
                )
            return _finalise_result(
                result,
                sorry_warnings=sorry_warnings,
                axiom_entries=axiom_entries,
                axiom_problems=axiom_problems,
            )
        diagnostics = parse_diagnostics(stderr + "\n" + stdout, default_file=files[0] if files else "<unknown>")
        sorry_warnings = parse_sorry_warnings(stderr + "\n" + stdout)
        result = CompileResult(
            ok=(not timed_out and code == 0),
            exit_code=code,
            stdout=stdout,
            stderr=stderr,
            duration_s=duration,
            diagnostics=diagnostics,
            backend="docker",
            network_enforced=True,
            timed_out=timed_out,
            commands=[argv],
        )
        hint = _permission_hint(stderr + "\n" + stdout)
        if hint:
            _attach_permission_hint(result, stderr + "\n" + stdout, hint)
        return _finalise_result(
            result,
            sorry_warnings=sorry_warnings,
            axiom_entries=[],
            axiom_problems=["sandbox produced no structured report; axiom audit unavailable"] if axiom_targets else [],
        )


def _permission_hint(output: str) -> str:
    """Actionable hint for the 0600 .olean failure of UID 1000."""
    if ".olean" in output and ("Permission denied" in output or "permission denied" in output):
        quote = chr(96)
        return (
            "Lean cache .olean files are not readable by the sandbox user: run "
            + quote + "chmod -R a+rX .lake" + quote + " on the host checkout"
        )
    return ""


def _attach_permission_hint(result: CompileResult, output: str, hint: str) -> None:
    if not hint:
        return
    if hint not in result.stderr:
        result.stderr = (result.stderr + "\n" + hint).strip()
    if not any(item.message == hint for item in result.diagnostics):
        result.diagnostics.append(
            Diagnostic(file="<sandbox>", line=0, column=0, severity="error", message=hint)
        )
        result.failed_checks.append("olean_permission")


def _probe_outputs(extraction: "SandboxExtraction") -> str:
    chunks: list[str] = []
    results = extraction.report.get("results", []) if isinstance(extraction.report, dict) else []
    for item in results:
        chunks.append(str(item.get("stderr") or item.get("stdout") or ""))
    return "\n".join(chunk for chunk in chunks if chunk)


def _extract_report(stdout: str) -> dict | None:
    if REPORT_BEGIN not in stdout:
        return None
    body = stdout.split(REPORT_BEGIN, 1)[1]
    body = body.split(REPORT_END, 1)[0]
    try:
        return json.loads(body.strip())
    except json.JSONDecodeError:
        return None


def select_compiler(
    *,
    prefer: str = "auto",
    manifest=None,
) -> Compiler:
    """Pick a backend honouring an explicit preference."""
    if prefer not in ("auto", "docker", "local"):
        raise SandboxError(f"unknown sandbox preference {prefer!r}; expected docker, local or auto")
    config = SandboxConfig.from_manifest(manifest) if manifest is not None else SandboxConfig()
    docker = DockerSandbox(config)
    local = LocalSandbox(timeout_seconds=config.timeout_seconds)
    if prefer == "docker":
        if not docker.available():
            raise SandboxUnavailable("requested docker backend is unavailable")
        return docker
    if prefer == "local":
        if not local.available():
            raise SandboxUnavailable("requested local backend is unavailable")
        return local
    if docker.available():
        return docker
    if local.available():
        return local
    raise SandboxUnavailable(
        "no Lean compiler backend available: install docker (recommended) or the pinned elan/lake toolchain"
    )


def detect_toolchain(repo_root: str | Path) -> str | None:
    """Read `lean-toolchain` next to the lakefile."""
    path = Path(repo_root) / "lean-toolchain"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


__all__ = [
    "ALLOWED_AXIOMS",
    "CompileResult",
    "Compiler",
    "Diagnostic",
    "DockerSandbox",
    "LocalSandbox",
    "SandboxConfig",
    "SandboxError",
    "SandboxUnavailable",
    "axiom_targets_for_sources",
    "build_axiom_check_source",
    "check_name_for",
    "detect_toolchain",
    "parse_axiom_output",
    "parse_diagnostics",
    "parse_sorry_warnings",
    "select_compiler",
]
