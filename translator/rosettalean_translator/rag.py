"""Mathlib/repository retrieval hook (the mandatory pre-generation alignment step).

Before a model is allowed to write Lean, the pipeline must ask *"does this
concept already exist?"*. Re-declaring `Nat.Prime` under a new name is the most
common way an LLM-generated formalisation becomes useless, so alignment is
mandatory: the prompt always contains the retrieval block, and unmatched
terminology is surfaced as an explicit *new definition proposal*.

The index is a plain JSONL corpus of declarations:

    {"name": "Nat.Prime", "kind": "def", "signature": "Nat -> Prop",
     "module": "Mathlib.Data.Nat.Prime.Basic", "doc": "..."}

It can be built from any Lean checkout with :func:`build_corpus_from_lean_files`
(no network, no Mathlib-specific assumptions).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_IDENT_SPLIT = re.compile(r"[^A-Za-z0-9]+")

# Only generic English stopwords: mathematical vocabulary must stay searchable.
STOPWORDS = frozenset(
    """
    a an the of for from in on at to into by with without and or not no if then else
    is are was were be been being this that these those there their its it as such
    every each all any some holds hold true false proof prove show suppose assume
    given we our let where which than
    """.split()
)


def _words(text: str) -> list[str]:
    """Split identifiers/prose into lowercase search tokens."""
    prepared = _CAMEL.sub(r"\1 \2", text)
    parts = _IDENT_SPLIT.split(prepared)
    tokens: list[str] = []
    for part in parts:
        token = part.lower()
        if len(token) < 2 or token in STOPWORDS:
            continue
        # Very light stemming so that "infinitely"/"infinite" and
        # "primes"/"prime" collide without a full Porter implementation.
        if len(token) > 5 and token.endswith("ly"):
            token = token[:-2]
        if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            token = token[:-1]
        if len(token) > 4 and token.endswith("e"):
            token = token[:-1]
        tokens.append(token)
    return tokens


def short_name(name: str) -> str:
    return name.split(".")[-1]


@dataclass(frozen=True)
class CorpusEntry:
    name: str
    kind: str = "unknown"
    signature: str = ""
    module: str = ""
    doc: str = ""
    tags: tuple[str, ...] = ()

    @property
    def short(self) -> str:
        return short_name(self.name)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "signature": self.signature,
            "module": self.module,
            "doc": self.doc,
        }
        if self.tags:
            payload["tags"] = list(self.tags)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CorpusEntry":
        if not isinstance(data, dict) or not data.get("name"):
            raise ValueError(f"corpus entry requires a 'name': {data!r}")
        return cls(
            name=str(data["name"]),
            kind=str(data.get("kind", "unknown")),
            signature=str(data.get("signature", "")),
            module=str(data.get("module", "")),
            doc=str(data.get("doc", "")),
            tags=tuple(str(t) for t in data.get("tags", [])),
        )


@dataclass(frozen=True)
class ScoredEntry:
    entry: CorpusEntry
    score: float
    source: str = "index"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.entry.name,
            "kind": self.entry.kind,
            "module": self.entry.module,
            "signature": self.entry.signature,
            "score": round(self.score, 3),
            "source": self.source,
        }


@dataclass
class AlignmentResult:
    query: str
    candidates: list[ScoredEntry] = field(default_factory=list)
    reuse: list[ScoredEntry] = field(default_factory=list)
    new_definitions: list[str] = field(default_factory=list)
    unknown_terms: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "reuse": [c.to_dict() for c in self.reuse],
            "candidates": [c.to_dict() for c in self.candidates],
            "new_definitions": list(self.new_definitions),
            "unknown_terms": list(self.unknown_terms),
        }

    def render_prompt_block(self) -> str:
        """Compact, deterministic block embedded into every generation prompt."""
        lines: list[str] = []
        if self.reuse:
            lines.append("EXISTING DECLARATIONS YOU MUST PREFER (reuse instead of redefining):")
            for scored in self.reuse:
                entry = scored.entry
                signature = entry.signature.strip().replace("\n", " ")
                if len(signature) > 220:
                    signature = signature[:217] + "..."
                lines.append(
                    f"- {entry.name}  [{entry.kind}]  module={entry.module or 'unknown'}  score={scored.score:.2f}\n"
                    f"    {signature}"
                )
        else:
            lines.append("EXISTING DECLARATIONS: no close match was found in the index.")
        if self.new_definitions:
            lines.append("NEW DEFINITION PROPOSALS (no existing Mathlib match -- justify before declaring):")
            for name in self.new_definitions:
                lines.append(f"- {name}")
        if self.unknown_terms:
            lines.append("UNMATCHED TERMS: " + ", ".join(self.unknown_terms))
        return "\n".join(lines)


class MathlibIndex:
    """BM25 index over Lean declarations."""

    def __init__(self, entries: Iterable[CorpusEntry], *, k1: float = 1.5, b: float = 0.75, source: str = "index") -> None:
        self.entries: list[CorpusEntry] = list(entries)
        self.k1 = k1
        self.b = b
        self.source = source
        self._tf: list[dict[str, int]] = []
        self._dl: list[int] = []
        self._df: dict[str, int] = {}
        self._vocab: set[str] = set()
        for entry in self.entries:
            tokens = self._entry_tokens(entry)
            counts: dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            self._tf.append(counts)
            self._dl.append(len(tokens))
            for token in counts:
                self._df[token] = self._df.get(token, 0) + 1
                self._vocab.add(token)
        self._avgdl = (sum(self._dl) / len(self._dl)) if self._dl else 0.0

    @staticmethod
    def _entry_tokens(entry: CorpusEntry) -> list[str]:
        # Declaration names are weighted by repetition: matching the concept
        # name must outrank matching a random doc word.
        tokens = _words(entry.name) * 3
        tokens += _words(entry.signature)
        tokens += _words(entry.doc)
        tokens += [tag.lower() for tag in entry.tags]
        return tokens

    # -- construction ------------------------------------------------------
    def add(self, entry: CorpusEntry) -> None:
        """Add an entry, rebuilding the (small) index tables."""
        self.entries.append(entry)
        self.__init__(self.entries, k1=self.k1, b=self.b, source=self.source)

    def extend(self, entries: Iterable[CorpusEntry]) -> None:
        merged = self.entries + list(entries)
        self.__init__(merged, k1=self.k1, b=self.b, source=self.source)

    @classmethod
    def from_jsonl(cls, path: str | Path, **kwargs: Any) -> "MathlibIndex":
        entries: list[CorpusEntry] = []
        for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{number}: invalid corpus JSON: {exc}") from exc
            entries.append(CorpusEntry.from_dict(payload))
        return cls(entries, **kwargs)

    def write_jsonl(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as handle:
            for entry in self.entries:
                handle.write(json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
        return target

    # -- retrieval ---------------------------------------------------------
    def _doc_freq(self, token: str) -> int:
        return self._df.get(token, 0)

    def _bm25(self, query_tokens: list[str], doc_index: int) -> float:
        counts = self._tf[doc_index]
        dl = self._dl[doc_index] or 1
        total = 0.0
        n = len(self.entries)
        for token in query_tokens:
            tf = counts.get(token, 0)
            if tf == 0:
                continue
            df = self._doc_freq(token)
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            denom = tf + self.k1 * (1.0 - self.b + self.b * dl / (self._avgdl or 1.0))
            total += idf * (tf * (self.k1 + 1.0)) / denom
        return total

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        kind: str | None = None,
        module_prefix: str | None = None,
        min_score: float = 0.0,
    ) -> list[ScoredEntry]:
        query_tokens = _words(query)
        query_lower = query.lower()
        results: list[ScoredEntry] = []
        for idx, entry in enumerate(self.entries):
            if kind and entry.kind != kind:
                continue
            if module_prefix and not entry.module.startswith(module_prefix):
                continue
            score = self._bm25(query_tokens, idx)
            name_lower = entry.name.lower()
            if name_lower in query_lower:
                score += 6.0
            else:
                # Short names are matched on token boundaries, never as raw
                # substrings: "Prime" must not match inside "primes" unless the
                # concept name itself was actually used.
                short_tokens = set(_words(entry.short))
                if short_tokens and short_tokens <= set(query_tokens):
                    score += 3.0
            if score > min_score:
                results.append(ScoredEntry(entry=entry, score=score, source=self.source))
        results.sort(key=lambda item: (-item.score, item.entry.name))
        return results[:limit]

    def align(
        self,
        nl_statement: str,
        *,
        proposed_names: Iterable[str] = (),
        limit: int = 8,
        min_reuse_score: float = 1.5,
        repo_index: "MathlibIndex | None" = None,
    ) -> AlignmentResult:
        """Return reuse candidates and explicit new-definition proposals."""
        candidates = self.search(nl_statement, limit=limit)
        if repo_index is not None:
            repo_candidates = repo_index.search(nl_statement, limit=limit)
            for candidate in repo_candidates:
                candidate.__dict__["source"] = "repository"  # frozen dataclass: dict bypass for source tag
            candidates = _dedupe(candidates + repo_candidates)[:limit]
            known = {entry.name for entry in self.entries} | {entry.name for entry in repo_index.entries}
            vocab = self._vocab | repo_index._vocab
        else:
            known = {entry.name for entry in self.entries}
            vocab = self._vocab

        reuse = [candidate for candidate in candidates if candidate.score >= min_reuse_score]
        new_definitions: list[str] = []
        for proposed in proposed_names:
            candidate_short = short_name(proposed)
            if not any(short_name(name) == candidate_short for name in known):
                if proposed not in new_definitions:
                    new_definitions.append(proposed)
        query_tokens = _words(nl_statement)
        unknown_terms = sorted({token for token in query_tokens if token not in vocab})
        if not reuse and not new_definitions:
            new_definitions = unknown_terms[:3]
        return AlignmentResult(
            query=nl_statement,
            candidates=candidates,
            reuse=reuse,
            new_definitions=new_definitions,
            unknown_terms=unknown_terms[:8],
        )


def _dedupe(items: list[ScoredEntry]) -> list[ScoredEntry]:
    seen: set[str] = set()
    out: list[ScoredEntry] = []
    for item in items:
        if item.entry.name in seen:
            continue
        seen.add(item.entry.name)
        out.append(item)
    return out


def build_corpus_from_lean_files(
    lean_files: Iterable[str | Path],
    *,
    module_prefix: str = "",
    root: str | Path | None = None,
    include_docs: bool = True,
) -> list[CorpusEntry]:
    """Extract a retrieval corpus from Lean sources (Mathlib or any repository).

    Uses the verifier's declaration parser, so the declaration/name boundaries
    match the admission tooling exactly.
    """
    from rosettalean_verifier.signature import parse_declarations

    entries: list[CorpusEntry] = []
    root_path = Path(root).resolve() if root else None
    for raw in lean_files:
        path = Path(raw)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        module = path.with_suffix("").as_posix().replace("/", ".")
        if root_path is not None:
            try:
                module = path.resolve().relative_to(root_path).with_suffix("").as_posix().replace("/", ".")
            except ValueError:
                pass
        if module_prefix:
            module = f"{module_prefix}.{module}" if module else module_prefix
        for decl in parse_declarations(text, include_defs=True):
            entries.append(
                CorpusEntry(
                    name=decl.name,
                    kind=decl.kind,
                    signature=decl.signature_text,
                    module=module,
                    doc="",
                    tags=("local",) if module_prefix else (),
                )
            )
    return entries


def discover_lean_files(root: str | Path, *, subdir: str = ".") -> list[Path]:
    base = Path(root) / subdir
    if not base.is_dir():
        return []
    return sorted(base.rglob("*.lean"))


__all__ = [
    "AlignmentResult",
    "CorpusEntry",
    "MathlibIndex",
    "ScoredEntry",
    "build_corpus_from_lean_files",
    "discover_lean_files",
    "short_name",
]
