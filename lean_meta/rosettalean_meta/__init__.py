"""RosettaLean lean_meta: Proof DAG extraction, SBOM layering and attribution scoring."""

__version__ = "0.1.0"

from .dag import canonical_dag_hash, finalize_dag, load_dag, validate_dag
from .scoring import AttributionConfig, AttributionResult, Contributor, score_dag
from .source_extract import extract_dag_from_source, extract_proof_tree_from_source

__all__ = [
    "AttributionConfig",
    "AttributionResult",
    "Contributor",
    "canonical_dag_hash",
    "extract_dag_from_source",
    "extract_proof_tree_from_source",
    "finalize_dag",
    "load_dag",
    "score_dag",
    "validate_dag",
]
