"""Shared helpers for the RosettaLean composite action scripts.

Each script is a small adapter around the installed `rosettalean_*` packages, so
the heavy logic and its tests live in the packages rather than in the workflow.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd()).resolve()
REPORT_DIR = Path(os.environ.get("REPORT_DIR") or ROOT / ".rosettalean" / "reports").resolve()


def ensure_report_dir() -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    return REPORT_DIR


def write_json(name: str, payload: Any) -> Path:
    target = ensure_report_dir() / name
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return target


def read_json(name: str) -> Any | None:
    target = REPORT_DIR / name
    if not target.is_file():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def emit(name: str, value: str) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        print(f"output {name}={value}")
        return
    with open(output, "a", encoding="utf-8") as handle:
        handle.write(f"{name}={value}\n")


def summary(markdown: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        print(markdown)
        return
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(markdown.rstrip() + "\n\n")


def annotation(violation: dict[str, Any], *, severity: str = "error") -> None:
    file = violation.get("file") or ""
    line = int(violation.get("line") or 0)
    message = str(violation.get("message") or violation.get("rule") or "violation").replace("\n", " ")
    rule = violation.get("rule", "")
    if file and line:
        print(f"::{severity} file={file},line={line}::[{rule}] {message}")
    elif file:
        print(f"::{severity} file={file}::[{rule}] {message}")
    else:
        print(f"::{severity}::[{rule}] {message}")


def load_manifest(*, required: bool = True):
    from rosettalean_verifier.manifest import Manifest, ManifestError

    path = Path(os.environ.get("CONFIG") or ROOT / "rosettalean.toml")
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        if required:
            raise SystemExit(f"rosettalean.toml not found at {path}")
        return None
    try:
        return Manifest.load(path)
    except ManifestError as exc:
        raise SystemExit(f"invalid rosettalean.toml: {exc}") from exc


def run_git(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def git_show(rev: str, path: str) -> str | None:
    if not rev:
        return None
    process = run_git(["show", f"{rev}:{path}"])
    return process.stdout if process.returncode == 0 else None


def read_diff() -> str:
    diff_path = REPORT_DIR / "change.diff"
    if diff_path.is_file():
        return diff_path.read_text(encoding="utf-8")
    return ""


def is_pr() -> bool:
    return os.environ.get("IS_PR", "").strip().lower() == "true"


def changed_files() -> list[str]:
    path = REPORT_DIR / "changed-files.txt"
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def head_loader(path: str) -> str | None:
    candidate = ROOT / path
    if candidate.is_file():
        try:
            return candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
    return None


def base_loader(path: str) -> str | None:
    return git_show(os.environ.get("BASE_SHA", ""), path)


def pr_author() -> str:
    return os.environ.get("PR_AUTHOR", "").strip()


def emit_annotations(report: dict[str, Any]) -> None:
    script = os.environ.get("GITHUB_ACTION_SCRIPT", "")
    for stage in report.get("stages", []):
        for violation in stage.get("violations", []):
            annotation(violation)


__all__ = [
    "ROOT",
    "REPORT_DIR",
    "annotation",
    "base_loader",
    "changed_files",
    "emit",
    "emit_annotations",
    "ensure_report_dir",
    "git_show",
    "head_loader",
    "is_pr",
    "load_manifest",
    "pr_author",
    "read_diff",
    "read_json",
    "run_git",
    "summary",
    "write_json",
]
