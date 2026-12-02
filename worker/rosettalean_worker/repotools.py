"""Local git operations used by the worker.

The worker clones the *upstream* repository anonymously, verifies locally, and then
publishes through the GitHub API (Git Data for a single commit, Contents as a
fallback, so the PAT never has to be embedded in a
git remote URL). Anything that needs a commit on disk therefore happens here.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    """Raised when a git command fails."""


def git_available() -> bool:
    return shutil.which("git") is not None


@dataclass
class GitRepo:
    path: Path
    git_bin: str = "git"

    def run(
        self,
        args: list[str],
        *,
        timeout: float = 300.0,
        check: bool = True,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
            }
        )
        if env_extra:
            env.update(env_extra)
        try:
            process = subprocess.run(
                [self.git_bin, *args],
                cwd=str(self.path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitError(f"git {args[0] if args else ''} failed to run: {exc}") from exc
        if check and process.returncode != 0:
            raise GitError(
                f"git {' '.join(args)} failed ({process.returncode}): "
                f"{(process.stderr or process.stdout)[-2000:]}"
            )
        return process

    # -- construction ------------------------------------------------------
    @classmethod
    def clone(
        cls,
        url: str,
        destination: str | Path,
        *,
        branch: str | None = None,
        depth: int | None = None,
        git_bin: str = "git",
        timeout: float = 600.0,
    ) -> "GitRepo":
        dest = Path(destination)
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        args = ["clone", "--quiet"]
        if branch:
            args += ["--branch", branch]
        if depth:
            args += ["--depth", str(depth)]
        args += [url, str(dest)]
        env = dict(os.environ)
        env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"})
        try:
            process = subprocess.run(
                [git_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitError(f"git clone failed to run: {exc}") from exc
        if process.returncode != 0:
            raise GitError(f"git clone failed: {(process.stderr or process.stdout)[-2000:]}")
        return cls(path=dest, git_bin=git_bin)

    @classmethod
    def init(cls, destination: str | Path, *, git_bin: str = "git") -> "GitRepo":
        dest = Path(destination)
        dest.mkdir(parents=True, exist_ok=True)
        repo = cls(path=dest, git_bin=git_bin)
        repo.run(["init", "-q", "-b", "main"])
        return repo

    # -- state -------------------------------------------------------------
    def current_branch(self) -> str:
        return self.run(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()

    def current_rev(self) -> str:
        return self.run(["rev-parse", "HEAD"]).stdout.strip()

    def rev_parse(self, ref: str) -> str | None:
        process = self.run(["rev-parse", "--verify", ref], check=False)
        return process.stdout.strip() if process.returncode == 0 else None

    def merge_base(self, other: str) -> str | None:
        process = self.run(["merge-base", other, "HEAD"], check=False)
        return process.stdout.strip() if process.returncode == 0 else None

    def status_porcelain(self) -> list[str]:
        return [line for line in self.run(["status", "--porcelain"]).stdout.splitlines() if line.strip()]

    def is_dirty(self) -> bool:
        return bool(self.status_porcelain())

    # -- mutation ----------------------------------------------------------
    def create_branch(self, name: str, *, start: str = "HEAD") -> None:
        self.run(["checkout", "-q", "-b", name, start])

    def add_all(self) -> None:
        self.run(["add", "-A"])

    def commit(
        self,
        message: str,
        *,
        author_name: str,
        author_email: str,
        allow_empty: bool = False,
    ) -> str:
        env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        args = ["commit", "-q", "-m", message]
        if allow_empty:
            args.insert(1, "--allow-empty")
        self.run(args, env_extra=env)
        return self.current_rev()

    def write_file(self, relative: str, content: str) -> Path:
        target = self.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def read_file(self, relative: str) -> str:
        return (self.path / relative).read_text(encoding="utf-8")

    def exists(self, relative: str) -> bool:
        return (self.path / relative).is_file()

    def diff(self, base_rev: str) -> str:
        """Unified diff from *base_rev* to the working tree (committed + staged)."""
        process = self.run(
            ["diff", "--no-color", "--no-ext-diff", "--find-renames", base_rev, "HEAD"],
            check=False,
        )
        head_diff = process.stdout
        # Include uncommitted changes as well, so verification sees the exact state.
        unstaged = self.run(["diff", "--no-color", "--no-ext-diff"], check=False).stdout
        return head_diff + unstaged

    def show(self, rev: str, relative: str) -> str | None:
        process = self.run(["show", f"{rev}:{relative}"], check=False)
        return process.stdout if process.returncode == 0 else None

    def changed_files(self, base_rev: str) -> list[str]:
        process = self.run(
            ["diff", "--name-only", "--find-renames", base_rev, "HEAD"],
            check=False,
        )
        return [line for line in process.stdout.splitlines() if line.strip()]

    def remote_url(self, name: str = "origin") -> str:
        process = self.run(["remote", "get-url", name], check=False)
        return process.stdout.strip() if process.returncode == 0 else ""

    def add_remote(self, name: str, url: str) -> None:
        existing = self.remote_url(name)
        if existing:
            self.run(["remote", "set-url", name, url])
        else:
            self.run(["remote", "add", name, url])

    def fetch(self, remote: str, refspec: str = "+refs/heads/*:refs/remotes/origin/*") -> None:
        self.run(["fetch", "-q", remote, refspec])


TempWorkspace = tempfile.TemporaryDirectory


__all__ = ["GitError", "GitRepo", "TempWorkspace", "git_available"]
