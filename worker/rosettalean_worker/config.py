"""Local-only worker configuration.

Secrets live exclusively in the volunteer's own configuration file or in their
environment. Nothing is uploaded anywhere; the only credential that ever leaves
the machine is the GitHub token, and only inside an `Authorization` header for the
API calls the worker itself performs.

Search order for the config file:

1. explicit `--config` path
2. `ROSETTALEAN_WORKER_CONFIG`
3. `./.rosettalean/worker.toml` (repository-scoped, git-ignored)
4. `%APPDATA%/rosettalean/worker.toml` on Windows, `~/.config/rosettalean/worker.toml` elsewhere
"""

from __future__ import annotations

import os
import csv
import subprocess
import tempfile
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when the worker configuration is missing or invalid."""


@dataclass
class GitHubConfig:
    token: str = ""
    api: str = "https://api.github.com"
    login: str = ""
    fork_owner: str = ""

    def redacted(self) -> dict[str, Any]:
        return {
            "token": "***" if self.token else "(missing)",
            "api": self.api,
            "login": self.login or "(unset)",
            "fork_owner": self.fork_owner or self.login,
        }


@dataclass
class RepositoryConfig:
    owner: str = ""
    name: str = ""
    clone_url: str = ""
    default_branch: str = "main"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"

    def resolved_clone_url(self) -> str:
        if self.clone_url:
            return self.clone_url
        return f"https://github.com/{self.owner}/{self.name}.git"

    def redacted(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "name": self.name,
            "clone_url": self.clone_url or "(public https)",
            "default_branch": self.default_branch,
        }


@dataclass
class TranslatorSettings:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    reasoning_model: str = ""
    execution_model: str = ""
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout: float = 180.0
    index_path: str = ""

    def redacted(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "api_key": "***" if self.api_key else "(missing)",
            "reasoning_model": self.reasoning_model or "(unset)",
            "execution_model": self.execution_model or "(unset)",
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "index_path": self.index_path or "(empty index)",
        }


@dataclass
class IdentitySettings:
    name: str = ""
    email: str = ""

    def redacted(self) -> dict[str, Any]:
        return {"name": self.name, "email": self.email}


@dataclass
class WorkerSettings:
    poll_interval_seconds: int = 30
    poll_timeout_seconds: int = 900
    max_repair_rounds: int = 3
    verifier_backend: str = "auto"
    workdir: str = ""
    extractor_backend: str = "auto"
    comment_on_failure: bool = True


@dataclass
class WorkerConfig:
    path: Path | None = None
    github: GitHubConfig = field(default_factory=GitHubConfig)
    repository: RepositoryConfig = field(default_factory=RepositoryConfig)
    translator: TranslatorSettings = field(default_factory=TranslatorSettings)
    identity: IdentitySettings = field(default_factory=IdentitySettings)
    worker: WorkerSettings = field(default_factory=WorkerSettings)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    # -- search ------------------------------------------------------------
    @staticmethod
    def default_paths(cwd: str | Path | None = None) -> list[Path]:
        candidates: list[Path] = []
        env = os.environ.get("ROSETTALEAN_WORKER_CONFIG")
        if env:
            candidates.append(Path(env))
        base = Path(cwd) if cwd else Path.cwd()
        candidates.append(base / ".rosettalean" / "worker.toml")
        if sys.platform == "win32":
            appdata = os.environ.get("APPDATA")
            if appdata:
                candidates.append(Path(appdata) / "rosettalean" / "worker.toml")
        candidates.append(Path.home() / ".config" / "rosettalean" / "worker.toml")
        return candidates

    @classmethod
    def find(cls, cwd: str | Path | None = None) -> Path:
        for candidate in cls.default_paths(cwd):
            if candidate.is_file():
                return candidate
        raise ConfigError(
            "no worker configuration found; run 'rosettalean-cli init' or pass --config"
        )

    @classmethod
    def load(cls, path: str | Path | None = None, *, env: dict[str, str] | None = None) -> "WorkerConfig":
        resolved = Path(path) if path else cls.find()
        if not resolved.is_file():
            raise ConfigError(f"configuration file not found: {resolved}")
        try:
            with resolved.open("rb") as handle:
                data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{resolved}: invalid TOML: {exc}") from exc
        config = cls.from_dict(data, path=resolved)
        config.apply_env(env if env is not None else dict(os.environ))
        config.validate(require_translator=False)
        return config

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, path: Path | None = None) -> "WorkerConfig":
        config = cls(path=path, raw=dict(data))
        github = data.get("github", {}) or {}
        repository = data.get("repository", {}) or {}
        translator = data.get("translator", {}) or {}
        identity = data.get("identity", {}) or {}
        worker = data.get("worker", {}) or {}
        config.github = GitHubConfig(
            token=str(github.get("token", "")),
            api=str(github.get("api", "https://api.github.com")),
            login=str(github.get("login", "")),
            fork_owner=str(github.get("fork_owner", "")),
        )
        config.repository = RepositoryConfig(
            owner=str(repository.get("owner", "")),
            name=str(repository.get("name", "")),
            clone_url=str(repository.get("clone_url", "")),
            default_branch=str(repository.get("default_branch", "main")),
        )
        config.translator = TranslatorSettings(
            base_url=str(translator.get("base_url", "https://api.openai.com/v1")),
            api_key=str(translator.get("api_key", "")),
            reasoning_model=str(translator.get("reasoning_model", translator.get("model", ""))),
            execution_model=str(translator.get("execution_model", translator.get("model", ""))),
            temperature=float(translator.get("temperature", 0.2)),
            max_tokens=int(translator.get("max_tokens", 8192)),
            timeout=float(translator.get("timeout", 180.0)),
            index_path=str(translator.get("index", "")),
        )
        config.identity = IdentitySettings(
            name=str(identity.get("name", "")),
            email=str(identity.get("email", "")),
        )
        config.worker = WorkerSettings(
            poll_interval_seconds=int(worker.get("poll_interval_seconds", 30)),
            poll_timeout_seconds=int(worker.get("poll_timeout_seconds", 900)),
            max_repair_rounds=int(worker.get("max_repair_rounds", 3)),
            verifier_backend=str(worker.get("verifier_backend", "auto")),
            workdir=str(worker.get("workdir", "")),
            extractor_backend=str(worker.get("extractor_backend", "auto")),
            comment_on_failure=bool(worker.get("comment_on_failure", True)),
        )
        return config

    def apply_env(self, env: dict[str, str]) -> None:
        def overlay(keys: list[str], setter) -> None:
            for key in keys:
                if env.get(key):
                    setter(env[key])

        overlay(["ROSETTALEAN_GITHUB_TOKEN", "GITHUB_TOKEN"], lambda v: setattr(self.github, "token", v))
        overlay(["ROSETTALEAN_GITHUB_API"], lambda v: setattr(self.github, "api", v.rstrip("/")))
        overlay(["ROSETTALEAN_LOGIN"], lambda v: setattr(self.github, "login", v))
        overlay(["ROSETTALEAN_FORK_OWNER"], lambda v: setattr(self.github, "fork_owner", v))
        if env.get("ROSETTALEAN_LOGIN") and not env.get("ROSETTALEAN_FORK_OWNER"):
            # the fork owner follows the authenticated login unless set explicitly
            self.github.fork_owner = env["ROSETTALEAN_LOGIN"]
        overlay(["ROSETTALEAN_REPO_OWNER"], lambda v: setattr(self.repository, "owner", v))
        overlay(["ROSETTALEAN_REPO_NAME"], lambda v: setattr(self.repository, "name", v))
        overlay(["ROSETTALEAN_CLONE_URL"], lambda v: setattr(self.repository, "clone_url", v))
        overlay(["ROSETTALEAN_TRANSLATOR_BASE_URL"], lambda v: setattr(self.translator, "base_url", v))
        overlay(["ROSETTALEAN_API_KEY", "ROSETTALEAN_TRANSLATOR_API_KEY"], lambda v: setattr(self.translator, "api_key", v))
        overlay(["ROSETTALEAN_REASONING_MODEL"], lambda v: setattr(self.translator, "reasoning_model", v))
        overlay(["ROSETTALEAN_EXECUTION_MODEL"], lambda v: setattr(self.translator, "execution_model", v))
        overlay(["ROSETTALEAN_INDEX"], lambda v: setattr(self.translator, "index_path", v))
        overlay(["ROSETTALEAN_IDENTITY_NAME"], lambda v: setattr(self.identity, "name", v))
        overlay(["ROSETTALEAN_IDENTITY_EMAIL"], lambda v: setattr(self.identity, "email", v))

    # -- validation --------------------------------------------------------
    def validate(self, *, require_translator: bool = True) -> None:
        problems: list[str] = []
        if not self.github.token:
            problems.append("github.token is missing (set it in the config or ROSETTALEAN_GITHUB_TOKEN)")
        if not self.github.login:
            problems.append("github.login is missing")
        if not self.github.fork_owner:
            self.github.fork_owner = self.github.login
        if not self.repository.owner or not self.repository.name:
            problems.append("repository.owner/name are required")
        if require_translator:
            if not self.translator.base_url:
                problems.append("translator.base_url is required")
            if not self.translator.execution_model:
                problems.append("translator.execution_model is required")
        if problems:
            raise ConfigError("invalid worker configuration:\n  " + "\n  ".join(problems))

    # -- persistence -------------------------------------------------------
    def to_toml(self) -> str:
        lines: list[str] = [
            "# RosettaLean worker configuration.",
            "# SECURITY: this file holds your GitHub token and model credentials.",
            "# It is git-ignored by default. Never share or commit it.",
            "",
            "[github]",
            f"api = {_quote(self.github.api)}",
            f"token = {_quote(self.github.token)}",
            f"login = {_quote(self.github.login)}",
            f"fork_owner = {_quote(self.github.fork_owner or self.github.login)}",
            "",
            "[repository]",
            f"owner = {_quote(self.repository.owner)}",
            f"name = {_quote(self.repository.name)}",
            f"default_branch = {_quote(self.repository.default_branch)}",
        ]
        if self.repository.clone_url:
            lines.append(f"clone_url = {_quote(self.repository.clone_url)}")
        lines += [
            "",
            "[translator]",
            f"base_url = {_quote(self.translator.base_url)}",
            f"api_key = {_quote(self.translator.api_key)}",
            f"reasoning_model = {_quote(self.translator.reasoning_model)}",
            f"execution_model = {_quote(self.translator.execution_model)}",
            f"temperature = {self.translator.temperature}",
            f"max_tokens = {self.translator.max_tokens}",
            f"timeout = {self.translator.timeout}",
        ]
        if self.translator.index_path:
            lines.append(f"index = {_quote(self.translator.index_path)}")
        lines += [
            "",
            "[identity]",
            f"name = {_quote(self.identity.name)}",
            f"email = {_quote(self.identity.email)}",
            "",
            "[worker]",
            f"poll_interval_seconds = {self.worker.poll_interval_seconds}",
            f"poll_timeout_seconds = {self.worker.poll_timeout_seconds}",
            f"max_repair_rounds = {self.worker.max_repair_rounds}",
            f"verifier_backend = {_quote(self.worker.verifier_backend)}",
            f"extractor_backend = {_quote(self.worker.extractor_backend)}",
            f"comment_on_failure = {str(self.worker.comment_on_failure).lower()}",
        ]
        if self.worker.workdir:
            lines.append(f"workdir = {_quote(self.worker.workdir)}")
        return "\n".join(lines) + "\n"

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self.path
        if target is None:
            raise ConfigError("no destination path for the configuration")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Apply permissions before writing credentials. A failed save leaves the
        # previous configuration untouched. mkstemp creates POSIX files as 0600.
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=".worker-", suffix=".tmp")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                if os.name == "nt":
                    system = Path(os.environ["SystemRoot"]) / "System32"
                    identity = subprocess.check_output(
                        [system / "whoami.exe", "/user", "/fo", "csv", "/nh"]
                    ).decode("ascii", errors="replace")
                    sid = next(csv.reader(identity.splitlines()))[1]
                    subprocess.run(
                        [system / "icacls.exe", temp, "/inheritance:r", "/grant:r", f"*{sid}:F"],
                        check=True, stdout=subprocess.DEVNULL,
                    )
                stream.write(self.to_toml())
            os.replace(temp, target)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ConfigError(f"could not securely save {target}: {exc}") from exc
        finally:
            temp.unlink(missing_ok=True)
        self.path = target
        return target

    def redacted(self) -> dict[str, Any]:
        return {
            "path": str(self.path) if self.path else "(unset)",
            "github": self.github.redacted(),
            "repository": self.repository.redacted(),
            "translator": self.translator.redacted(),
            "identity": self.identity.redacted(),
            "worker": {
                "poll_interval_seconds": self.worker.poll_interval_seconds,
                "poll_timeout_seconds": self.worker.poll_timeout_seconds,
                "max_repair_rounds": self.worker.max_repair_rounds,
                "verifier_backend": self.worker.verifier_backend,
                "extractor_backend": self.worker.extractor_backend,
                "workdir": self.worker.workdir or "(temp)",
            },
        }


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


__all__ = [
    "ConfigError",
    "GitHubConfig",
    "IdentitySettings",
    "RepositoryConfig",
    "TranslatorSettings",
    "WorkerConfig",
    "WorkerSettings",
]
