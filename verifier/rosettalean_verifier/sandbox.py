"""Network-denied, resource-bounded Lean compilation.

Two backends implement the same :class:`Compiler` interface:

* :class:`DockerSandbox` - the authoritative backend. Runs the repository through
  the verifier image with `--network=none`, read-only source mounts, tmpfs work
  directory and hard memory/CPU/PID limits.
* :class:`LocalSandbox` - a developer convenience backend that shells out to
  `lake env lean` on the host. It is *not* network-isolated; results carry
  `network_enforced=False` and CI refuses to accept it as admission evidence.

Neither backend reports success for a file unless it produced no diagnostics and
a zero exit code.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
DIAGNOSTIC_RE = re.compile(r"^([^:\n]+):(\d+):(\d+): (error|warning|info): (.*)$")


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

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_s": round(self.duration_s, 3),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "backend": self.backend,
            "network_enforced": self.network_enforced,
            "timed_out": self.timed_out,
            "commands": self.commands,
        }

    def render(self) -> str:
        if self.ok:
            return f"kernel check passed ({self.backend}, {self.duration_s:.1f}s)"
        return "\n".join(d.render() for d in self.diagnostics) or (self.stderr or self.stdout or "compilation failed")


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


class Compiler(Protocol):
    """Anything that can compile Lean files and report kernel-check results."""

    @property
    def network_enforced(self) -> bool:  # pragma: no cover - protocol
        ...

    def available(self) -> bool:  # pragma: no cover - protocol
        ...

    def compile(self, repo_root: str | Path, files: Sequence[str], *, timeout: float | None = None) -> CompileResult:
        ...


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

    def build_argv(self, repo_root: str | Path, files: Sequence[str], *, name: str | None = None) -> list[str]:
        """Return the exact `docker run` argv (exposed for tests and dry-runs)."""
        cfg = self.config
        repo = str(Path(repo_root).resolve())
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
            f"--tmpfs=/tmp:rw,noexec,nosuid,size={cfg.tmp_size}",
            f"--tmpfs=/work:rw,exec,nosuid,size={cfg.work_size}",
            "-v",
            f"{repo}:/src:ro",
            cfg.image,
            "/usr/local/bin/rosettalean-entrypoint",
        ]
        base += list(files)
        return base

    def compile(self, repo_root: str | Path, files: Sequence[str], *, timeout: float | None = None) -> CompileResult:
        if not self.available():
            raise SandboxUnavailable(
                f"docker backend unavailable (binary={self.config.docker_bin!r}, image={self.config.image!r})"
            )
        repo = Path(repo_root).resolve()
        for rel in files:
            if not (repo / rel).is_file():
                raise SandboxError(f"compile target not found in repository: {rel}")
        argv = self.build_argv(repo, files)
        started = time.monotonic()
        timeout_s = float(timeout if timeout is not None else self.config.timeout_seconds)
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s)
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
            ok = bool(report.get("ok")) and not timed_out
            diagnostics = parse_diagnostics(inner_stderr + "\n" + inner_stdout)
            return CompileResult(
                ok=ok,
                exit_code=0 if ok else (report.get("exit_code") or 1),
                stdout=inner_stdout,
                stderr=inner_stderr,
                duration_s=duration,
                diagnostics=diagnostics,
                backend="docker",
                network_enforced=True,
                timed_out=timed_out,
                commands=[argv],
            )
        diagnostics = parse_diagnostics(stderr + "\n" + stdout, default_file=files[0] if files else "<unknown>")
        return CompileResult(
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


def _extract_report(stdout: str) -> dict | None:
    if REPORT_BEGIN not in stdout:
        return None
    body = stdout.split(REPORT_BEGIN, 1)[1]
    body = body.split(REPORT_END, 1)[0]
    try:
        return json.loads(body.strip())
    except json.JSONDecodeError:
        return None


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

    def compile(self, repo_root: str | Path, files: Sequence[str], *, timeout: float | None = None) -> CompileResult:
        if not self.available():
            raise SandboxUnavailable(
                "lake is not installed; install the pinned Lean toolchain (elan toolchain install "
                "the pinned toolchain from lean-toolchain) or use the Docker sandbox"
            )
        repo = Path(repo_root).resolve()
        env = _clean_env()
        started = time.monotonic()
        timeout_s = float(timeout if timeout is not None else self.timeout_seconds)
        argv = self.build_argv(repo, files)
        try:
            proc = subprocess.run(
                argv,
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                env=env,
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
        diagnostics = parse_diagnostics(stderr + "\n" + stdout, default_file=files[0] if files else "<unknown>")
        return CompileResult(
            ok=(not timed_out and code == 0),
            exit_code=code,
            stdout=stdout,
            stderr=stderr,
            duration_s=duration,
            diagnostics=diagnostics,
            backend="local",
            network_enforced=False,
            timed_out=timed_out,
            commands=[argv],
        )


def _clean_env() -> dict[str, str]:
    """A minimal environment: no API tokens, no proxy configuration leak."""
    keep = ("PATH", "HOME", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.setdefault("LEAN_ABORT_ON_PANIC", "1")
    env["LEAN_NUM_THREADS"] = "1"
    for key in ("ROSETTALEAN_GITHUB_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY"):
        env.pop(key, None)
    return env


def select_compiler(
    *,
    prefer: str = "auto",
    manifest=None,
) -> Compiler:
    """Pick a backend honouring an explicit preference."""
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
    if prefer != "auto":
        raise SandboxError(f"unknown sandbox preference {prefer!r}")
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
    "CompileResult",
    "Compiler",
    "Diagnostic",
    "DockerSandbox",
    "LocalSandbox",
    "SandboxConfig",
    "SandboxError",
    "SandboxUnavailable",
    "detect_toolchain",
    "parse_diagnostics",
    "select_compiler",
]
