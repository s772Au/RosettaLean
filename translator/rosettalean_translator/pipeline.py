"""End-to-end translation pipeline: NL -> Lean -> paired narrative.

The pipeline joins three subsystems:

* :class:`Formalizer` (NL -> Lean, repair loop, trajectory);
* :class:`Informalizer` (DAG + proof tree -> structured Markdown);
* :class:`PairDocument` (verifier-side canonical frontmatter writer).

Downstream consumers (worker, Action, CLI) use :class:`TranslationPipeline` rather
than the individual pieces so that status, hashes, dependency layer split and
contributor ordering are produced in exactly one place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rosettalean_verifier.pairmodel import PairDocument, build_pair, contributors_from_scores, dependencies_from_dag

from .formalize import FormalizationRequest, FormalizationResult, Formalizer
from .informalize import InformalizationRequest, InformalizationResult, Informalizer
from .providers import ProviderRouter, RouterConfig
from .rag import MathlibIndex, build_corpus_from_lean_files, discover_lean_files


@dataclass
class TranslationPipeline:
    router: ProviderRouter
    index: MathlibIndex
    compiler: Any | None = None
    repo_index: MathlibIndex | None = None
    trajectory_dir: Path | None = None
    max_repair_rounds: int = 3
    enrich_narrative: bool = False
    min_reuse_score: float = 1.5

    @classmethod
    def from_config(
        cls,
        config: RouterConfig,
        index: MathlibIndex,
        *,
        compiler: Any | None = None,
        repo_index: MathlibIndex | None = None,
        trajectory_dir: str | Path | None = None,
        max_repair_rounds: int = 3,
        enrich_narrative: bool = False,
    ) -> "TranslationPipeline":
        router = ProviderRouter.from_config(config)
        return cls(
            router=router,
            index=index,
            compiler=compiler,
            repo_index=repo_index,
            trajectory_dir=Path(trajectory_dir) if trajectory_dir else None,
            max_repair_rounds=max_repair_rounds,
            enrich_narrative=enrich_narrative,
        )

    # -- formalisation -----------------------------------------------------
    def formalize(
        self,
        request: FormalizationRequest,
        *,
        trajectory_path: str | Path | None = None,
    ) -> FormalizationResult:
        formalizer = Formalizer(
            self.router,
            self.index,
            compiler=self.compiler,
            repo_index=self.repo_index,
            trajectory_dir=self.trajectory_dir,
            max_repair_rounds=self.max_repair_rounds,
            min_reuse_score=self.min_reuse_score,
        )
        return formalizer.run(request, trajectory_path=trajectory_path)

    # -- informalisation ---------------------------------------------------
    def informalize(self, request: InformalizationRequest) -> InformalizationResult:
        informalizer = Informalizer(self.router, enrich=self.enrich_narrative)
        return informalizer.render(request)

    # -- pair assembly -----------------------------------------------------
    def build_pair(
        self,
        *,
        theorem_id: str,
        lean_file: str,
        source_ref: str,
        dag: dict[str, Any],
        narrative: InformalizationResult,
        contributors: list[dict[str, Any]],
        joint_attribution: str,
        formalization: FormalizationResult | None = None,
        title: str | None = None,
        domain: str | None = None,
        formal_statement: str | None = None,
        status: str | None = None,
        trajectory_hash: str | None = None,
        dag_hash: str = "",
        round_decimals: int = 2,
    ) -> PairDocument:
        """Assemble the paired Markdown document from pipeline outputs."""
        if status is None:
            status = "verified" if (formalization is not None and formalization.verified) else "open_sorry"
        if status == "verified":
            if formalization is None or not formalization.verified:
                raise ValueError("cannot mark a pair verified without a kernel-checked formalisation")
            resolved_hash = trajectory_hash or formalization.trajectory_hash
        else:
            resolved_hash = trajectory_hash or (formalization.trajectory_hash if formalization else "")
        deps = dependencies_from_dag(dag)
        normalized_contributors = contributors_from_scores(contributors, round_decimals=round_decimals)
        return build_pair(
            theorem_id=theorem_id,
            lean_file=lean_file,
            status=status,
            source_ref=source_ref,
            dependencies=deps,
            contributors=normalized_contributors,
            trajectory_hash=resolved_hash,
            dag_hash=dag_hash,
            title=title,
            domain=domain,
            formal_statement=formal_statement,
            joint_attribution=joint_attribution,
            body=narrative.markdown,
        )

    # -- repository index --------------------------------------------------
    def load_repository_index(self, root: str | Path, subdir: str = ".") -> MathlibIndex:
        files = discover_lean_files(root, subdir=subdir)
        entries = build_corpus_from_lean_files(files, root=root)
        self.repo_index = MathlibIndex(entries, source="repository")
        return self.repo_index


def empty_index() -> MathlibIndex:
    return MathlibIndex([])


__all__ = ["TranslationPipeline", "empty_index"]
