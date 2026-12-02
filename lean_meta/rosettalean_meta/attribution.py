"""Map DAG declarations to authors using git history.

The proof DAG says *which* declarations matter; git blame says *who* wrote them.
Blame is computed per declaration over the exact line range recorded by the
declaration parser, so a declaration touched by three authors is split three ways
by line share rather than awarded to whoever committed last.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rosettalean_verifier.gitutil import blame, show_blob
from rosettalean_verifier.tokenize import tokenize

from .source_extract import collect_declarations

BOT_PATTERNS = (
    re.compile(r"\[bot\]", re.IGNORECASE),
    re.compile(r"github-actions", re.IGNORECASE),
    re.compile(r"dependabot", re.IGNORECASE),
    re.compile(r"renovate", re.IGNORECASE),
    re.compile(r"automation", re.IGNORECASE),
)
HANDLE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class AttributionError(ValueError):
    """Raised when git history cannot be mapped onto the DAG."""


@dataclass
class Authorship:
    by_node: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    authors: dict[str, dict[str, Any]] = field(default_factory=dict)
    rev: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "authors": dict(self.authors),
            "by_node": {key: list(value) for key, value in self.by_node.items()},
            "warnings": list(self.warnings),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Authorship":
        return cls(
            by_node={str(k): list(v) for k, v in dict(data.get("by_node", {})).items()},
            authors={str(k): dict(v) for k, v in dict(data.get("authors", {})).items()},
            rev=str(data.get("rev", "")),
            warnings=[str(item) for item in data.get("warnings", [])],
        )

    @classmethod
    def from_json(cls, path: str | Path) -> "Authorship":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target


def _is_bot(name: str, email: str) -> bool:
    haystack = f"{name} {email}"
    return any(pattern.search(haystack) for pattern in BOT_PATTERNS)


def _handle_from_email(email: str, name: str) -> str | None:
    local = email.split("@")[0] if email else ""
    if local and local not in ("noreply", "none"):
        candidate = local.replace("+", "-")
        if HANDLE_RE.match(candidate):
            return candidate
    fallback = re.sub(r"[^A-Za-z0-9_.-]", "-", name).strip("-")
    return fallback or None


def _code_lines_at_rev(
    root: Path,
    path: str,
    rev: str,
    cache: dict[str, set[int]],
) -> set[int]:
    """Lines that contain real code at *rev* (comments and blank lines excluded).

    Blame attributes every line, including comments and whitespace. Without this
    filter a contributor could "own" a declaration by adding blank lines or
    comment banners inside its range (red-team P1-04: empty-line credit theft).
    """
    if path in cache:
        return cache[path]
    source = show_blob(root, rev, path)
    if source is None:
        candidate = root / path
        source = candidate.read_text(encoding="utf-8", errors="replace") if candidate.is_file() else ""
    lines = {token.line for token in tokenize(source) if token.kind not in ("comment", "eof")}
    cache[path] = lines
    return lines


def authorship_from_git(
    root: str | Path,
    dag: dict[str, Any],
    *,
    rev: str = "HEAD",
    theorems_root: str = "theorems",
    lean_files: list[str] | None = None,
) -> Authorship:
    """Blame every project-layer declaration of the DAG at *rev*."""
    root_path = Path(root)
    local_index = collect_declarations(
        root_path,
        theorems_root=theorems_root,
        lean_files=lean_files,
    )
    project_ids = [str(node["id"]) for node in dag.get("nodes", []) if node.get("layer") == "project"]
    authorship = Authorship(rev=rev)
    blame_cache: dict[str, dict[int, Any]] = {}
    code_cache: dict[str, set[int]] = {}

    for node_id in project_ids:
        local = local_index.get(node_id)
        if local is None:
            # short-name fallback for namespace-less repositories
            candidates = [
                value
                for key, value in local_index.items()
                if not key.startswith("short:") and value.name.split(".")[-1] == node_id.split(".")[-1]
            ]
            if len(candidates) == 1:
                local = candidates[0]
        if local is None:
            authorship.warnings.append(f"declaration {node_id!r} not found in the checkout")
            continue
        path = local.file
        if path not in blame_cache:
            blame_cache[path] = blame(root_path, path, rev=rev)
        line_blame = blame_cache[path]
        if not line_blame:
            authorship.warnings.append(f"git blame unavailable for {path!r}")
            continue
        start = local.declaration.line
        end = max(start, local.declaration.end_line)
        code_lines = _code_lines_at_rev(root_path, path, rev, code_cache)
        counts: dict[str, dict[str, Any]] = {}
        for line_number in range(start, end + 1):
            # Blank lines and comments do not carry authorship: counting only real
            # code lines prevents "empty line" credit theft inside a declaration.
            if line_number not in code_lines:
                continue
            entry = line_blame.get(line_number)
            if entry is None:
                continue
            if _is_bot(entry.author, entry.email):
                continue
            key = entry.email.casefold() if entry.email else entry.author.casefold()
            record = counts.setdefault(
                key,
                {
                    "id": key,
                    "name": entry.author or "unknown",
                    "email": entry.email or "",
                    "handle": _handle_from_email(entry.email, entry.author or ""),
                    "count": 0,
                },
            )
            record["count"] += 1
        total = sum(record["count"] for record in counts.values())
        if not total:
            authorship.warnings.append(f"no attributed lines for declaration {node_id!r}")
            continue
        shares: list[dict[str, Any]] = []
        for key, record in sorted(counts.items()):
            author = {
                "id": key,
                "name": record["name"],
                "email": record["email"],
                "handle": record["handle"],
            }
            authorship.authors[key] = author
            shares.append({**author, "share": record["count"] / total})
        authorship.by_node[node_id] = shares
    return authorship


def authorship_from_authors(
    dag: dict[str, Any],
    authors: list[dict[str, Any]],
) -> Authorship:
    """Synthesise authorship when git history is unavailable (e.g. CI mirrors).

    Each entry maps a declaration to one author with an explicit share.
    """
    mapping: dict[str, list[dict[str, Any]]] = {}
    authorship = Authorship(rev="synthetic")
    for entry in authors:
        node = str(entry["declaration"])
        key = str(entry.get("email") or entry.get("id") or entry.get("name"))
        author = {
            "id": key,
            "name": str(entry.get("name") or key),
            "email": str(entry.get("email") or ""),
            "handle": entry.get("handle"),
        }
        authorship.authors[key] = author
        mapping.setdefault(node, []).append({**author, "share": float(entry.get("share", 1.0))})
    for node, shares in mapping.items():
        total = sum(item["share"] for item in shares) or 1.0
        for item in shares:
            item["share"] = item["share"] / total
    authorship.by_node = mapping
    return authorship


__all__ = [
    "AttributionError",
    "Authorship",
    "authorship_from_authors",
    "authorship_from_git",
]
