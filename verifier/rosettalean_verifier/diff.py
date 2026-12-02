"""Unified-diff parsing and path policy.

The verifier never trusts the working tree to describe what a PR changed: it
consumes `git diff` output (or the GitHub `pulls/{n}.diff` payload) directly.
Two consequences matter for security:

* a **rename** must be checked against the policy on *both* sides, otherwise a
  contributor can move `.github/workflows/ci.yml` to a benign name and back;
* a **deletion** of a protected file is a modification of protected state and
  must also be rejected.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

from .rules import Violation

_HUNK_RE = re.compile(r"^@@ -(?P<o_s>\d+)(?:,(?P<o_n>\d+))? \+(?P<n_s>\d+)(?:,(?P<n_n>\d+))? @@")


@dataclass
class Hunk:
    old_start: int
    old_length: int
    new_start: int
    new_length: int
    lines: list[str] = field(default_factory=list)

    @property
    def added_lines(self) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        new_ln = self.new_start
        for raw in self.lines:
            if raw.startswith("+"):
                out.append((new_ln, raw[1:]))
                new_ln += 1
            elif raw.startswith(" "):
                new_ln += 1
        return out

    @property
    def removed_lines(self) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        old_ln = self.old_start
        for raw in self.lines:
            if raw.startswith("-"):
                out.append((old_ln, raw[1:]))
                old_ln += 1
            elif raw.startswith(" "):
                old_ln += 1
        return out


@dataclass
class FilePatch:
    old_path: str | None
    new_path: str | None
    status: str  # modified | added | deleted | renamed | copied | binary
    hunks: list[Hunk] = field(default_factory=list)
    binary: bool = False
    old_mode: str | None = None
    new_mode: str | None = None

    @property
    def display_path(self) -> str:
        return self.new_path or self.old_path or "<unknown>"

    @property
    def touched_paths(self) -> list[str]:
        return [p for p in (self.old_path, self.new_path) if p]

    @property
    def added_lines(self) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for hunk in self.hunks:
            out.extend(hunk.added_lines)
        return out

    @property
    def removed_lines(self) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for hunk in self.hunks:
            out.extend(hunk.removed_lines)
        return out

    def is_tex_lean(self) -> bool:
        return any((p or "").endswith(".lean") for p in self.touched_paths)


def _unquote_git_path(raw: str) -> str:
    """Undo git's C-style quoting of paths containing spaces/quotes/unicode."""
    if not raw.startswith('"'):
        return raw
    out: list[str] = []
    i = 1
    while i < len(raw):
        ch = raw[i]
        if ch == '"':
            break
        if ch == "\\":
            i += 1
            if i >= len(raw):
                break
            esc = raw[i]
            if esc == "n":
                out.append("\n")
            elif esc == "t":
                out.append("\t")
            elif esc == "r":
                out.append("\r")
            elif esc == "a":
                out.append("\a")
            elif esc == "b":
                out.append("\b")
            elif esc == "f":
                out.append("\f")
            elif esc == "v":
                out.append("\v")
            elif esc in ('"', "\\"):
                out.append(esc)
            elif esc.isdigit():
                octal = esc
                for _ in range(2):
                    if i + 1 < len(raw) and raw[i + 1].isdigit():
                        i += 1
                        octal += raw[i]
                out.append(chr(int(octal, 8)))
            else:
                out.append(esc)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_git_prefix(path: str) -> str:
    if path.startswith("a/") or path.startswith("b/") or path.startswith("w/"):
        return path[2:]
    return path


def _clean_header_path(line: str) -> str | None:
    body = line[4:].strip()
    if body == "/dev/null":
        return None
    body = _unquote_git_path(body)
    # Timestamps after a TAB appear in plain `diff -u` output.
    if "\t" in body:
        body = body.split("\t", 1)[0]
    return _strip_git_prefix(body)


def parse_diff(text: str) -> list[FilePatch]:
    """Parse `git diff` (unified) output into structured file patches."""
    patches: list[FilePatch] = []
    current: FilePatch | None = None
    hunk: Hunk | None = None
    old_remaining = new_remaining = 0
    rename_from: str | None = None
    rename_to: str | None = None

    lines = text.splitlines()

    def close_hunk() -> None:
        nonlocal hunk, old_remaining, new_remaining
        if current is not None and hunk is not None:
            current.hunks.append(hunk)
        hunk = None
        old_remaining = new_remaining = 0

    def close_file() -> None:
        nonlocal current, rename_from, rename_to
        close_hunk()
        if current is not None:
            if rename_from is not None or rename_to is not None:
                current.old_path = rename_from
                current.new_path = rename_to
                current.status = "renamed"
            if current.new_path is None and current.old_path is not None:
                current.status = "deleted"
            if current.old_path is None and current.new_path is not None:
                current.status = "added"
            patches.append(current)
        current = None
        rename_from = rename_to = None

    for line in lines:
        if line.startswith("diff --git"):
            close_file()
            current = FilePatch(old_path=None, new_path=None, status="modified")
            continue

        if line.startswith("diff --cc") or line.startswith("diff --combined"):
            close_file()
            current = FilePatch(old_path=None, new_path=None, status="modified")
            continue

        if current is None:
            continue

        if line.startswith("@@"):
            if hunk is not None and (old_remaining > 0 or new_remaining > 0):
                close_hunk()
            m = _HUNK_RE.match(line)
            if not m:
                continue
            hunk = Hunk(
                old_start=int(m.group("o_s")),
                old_length=int(m.group("o_n") or "1"),
                new_start=int(m.group("n_s")),
                new_length=int(m.group("n_n") or "1"),
            )
            old_remaining = hunk.old_length
            new_remaining = hunk.new_length
            continue

        # hunk body while counts remain
        if hunk is not None and (old_remaining > 0 or new_remaining > 0):
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                hunk.lines.append(line)
                new_remaining -= 1
                continue
            if line.startswith("-"):
                hunk.lines.append(line)
                old_remaining -= 1
                continue
            if line.startswith(" ") or line == "":
                hunk.lines.append(" " + line[1:] if line else " ")
                old_remaining -= 1
                new_remaining -= 1
                continue
            # malformed body: close and fall through to metadata handling
            close_hunk()

        if line.startswith("---"):
            current.old_path = _clean_header_path(line)
            continue
        if line.startswith("+++"):
            current.new_path = _clean_header_path(line)
            continue
        if line.startswith("new file mode"):
            current.status = "added"
            current.old_path = None
            continue
        if line.startswith("deleted file mode"):
            current.status = "deleted"
            current.new_path = None
            continue
        if line.startswith("old mode"):
            current.old_mode = line.split(" ", 2)[-1].strip()
            continue
        if line.startswith("new mode"):
            current.new_mode = line.split(" ", 2)[-1].strip()
            continue
        if line.startswith("rename from"):
            rename_from = _unquote_git_path(line[len("rename from"):].strip())
            continue
        if line.startswith("rename to"):
            rename_to = _unquote_git_path(line[len("rename to"):].strip())
            continue
        if line.startswith("copy from") or line.startswith("copy to"):
            key, _, value = line.partition(" ")
            target = _unquote_git_path(value.strip())
            if key == "copy from":
                current.old_path = target
                current.status = "copied"
            else:
                current.new_path = target
            continue
        if line.startswith("Binary files") or line.startswith("GIT binary patch"):
            current.binary = True
            current.status = "binary"
            continue

    close_file()
    return patches


def _norm(path: str) -> str:
    return path.replace("\\", "/").strip("/")


def _pattern_matches(path: str, pattern: str) -> bool:
    path_cf = _norm(path).casefold()
    pattern_cf = _norm(pattern).casefold()
    if fnmatch.fnmatchcase(path_cf, pattern_cf):
        return True
    # A directory pattern such as 'scripts' also protects its whole subtree.
    return path_cf.startswith(pattern_cf.rstrip("/") + "/")


def protected_file_violations(
    patches: list[FilePatch],
    protected_patterns: list[str],
    *,
    author_is_maintainer: bool = False,
    file_prefix: str = "",
) -> list[Violation]:
    """Return violations for protected-path edits and unsafe path shapes."""
    violations: list[Violation] = []
    for patch in patches:
        seen_paths: set[str] = set()
        for path in patch.touched_paths:
            norm = _norm(path)
            if norm in seen_paths:
                continue
            seen_paths.add(norm)
            if norm.startswith("../") or "/../" in norm or norm == "..":
                violations.append(
                    Violation(
                        rule="path_traversal",
                        category="path_policy",
                        severity="error",
                        message=f"diff touches a path outside the repository: {path}",
                        remediation="Reject the patch; paths must stay inside the repository.",
                        file=path,
                        line=0,
                        column=0,
                        snippet=path,
                    )
                )
            if author_is_maintainer:
                continue
            for pattern in protected_patterns:
                if _pattern_matches(norm, pattern):
                    violations.append(
                        Violation(
                            rule="protected_file",
                            category="path_policy",
                            severity="error",
                            message=(
                                f"ordinary contributor PR modifies protected path {path!r} "
                                f"(matches {pattern!r})"
                            ),
                            remediation=(
                                "Protected files may only change through a maintainer-authored PR. "
                                "Split the metadata change out of this pull request."
                            ),
                            file=file_prefix + path,
                            line=0,
                            column=0,
                            snippet=path,
                        )
                    )
                    break
    return violations


def changed_lean_files(patches: list[FilePatch]) -> list[FilePatch]:
    return [p for p in patches if p.is_tex_lean() and p.status != "deleted"]


def changed_pairs(patches: list[FilePatch]) -> tuple[list[str], list[str]]:
    """Split changed paths into .lean and .md lists (relative, normalised)."""
    lean: list[str] = []
    docs: list[str] = []
    for patch in patches:
        for path in patch.touched_paths:
            norm = _norm(path)
            if norm.endswith(".lean"):
                if norm not in lean:
                    lean.append(norm)
            elif norm.endswith(".md"):
                if norm not in docs:
                    docs.append(norm)
    return lean, docs
