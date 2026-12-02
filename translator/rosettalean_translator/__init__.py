"""RosettaLean translator: NL <-> Lean 4 pipelines over OpenAI-compatible endpoints."""

__version__ = "0.1.0"

from .informalize import InformalizationResult, Informalizer
from .pipeline import TranslationPipeline
from .providers import (
    Completion,
    MockProvider,
    OpenAICompatibleProvider,
    ProviderError,
    ProviderRouter,
    RouteConfig,
    RouterConfig,
)
from .rag import AlignmentResult, CorpusEntry, MathlibIndex
from .formalize import FormalizationRequest, FormalizationResult, Formalizer
from .trajectory import TrajectoryWriter, read_trajectory, summarize_trajectory

__all__ = [
    "AlignmentResult",
    "Completion",
    "CorpusEntry",
    "FormalizationRequest",
    "FormalizationResult",
    "Formalizer",
    "InformalizationResult",
    "Informalizer",
    "MathlibIndex",
    "MockProvider",
    "OpenAICompatibleProvider",
    "ProviderError",
    "ProviderRouter",
    "RouteConfig",
    "RouterConfig",
    "TrajectoryWriter",
    "TranslationPipeline",
    "read_trajectory",
    "summarize_trajectory",
]
