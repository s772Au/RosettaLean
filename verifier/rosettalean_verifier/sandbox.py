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
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
DIAGNOSTIC_RE = re.compile(r"^([^:\n]+):(\d+):(\d+): (error|warning|info): (.*)$")
SORRY_WARNING_RE = re.compile(r"declaration uses 'sorry'|declaration uses \"sorry\"")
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
    """Derive theorem/lemma declarations to audit from changed Lean sources."""
    from .signature import parse_declarations

    targets: dict[str, list[str]] = {}
    for path, source in sources.items():
        declarations = [decl.name for decl in parse_declarations(source) if decl.kind in ("theorem", "lemma")]
        if declarations:
            targets[path] = declarations
    return targets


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
    memory_limit: str = "4g"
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
        base += [
            f"--tmpfs=/tmp:rw,noexec,nosuid,size={cfg.tmp_size}",
            f"--tmpfs=/work:rw,exec,nosuid,size={cfg.work_size}",
            "-v",
            f"{repo}:/src:ro",
            cfg.image,
            "/usr/local/bin/rosettalean-entrypoint",
        ]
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
        return _finalise_result(
            result,
            sorry_warnings=sorry_warnings,
            axiom_entries=[],
            axiom_problems=["sandbox produced no structured report; axiom audit unavailable"] if axiom_targets else [],
        )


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
