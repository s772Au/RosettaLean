"""RosettaLean edge worker: a zero-server, GitHub-native formalisation client."""

__version__ = "0.1.0"

from .config import GitHubConfig, IdentitySettings, RepositoryConfig, TranslatorSettings, WorkerConfig, WorkerSettings
from .claims import ClaimCoordinator, ClaimGranted, ClaimLost, ClaimTimeout
from .github import GitHubClient, GitHubError, Issue, IssueComment
from .runner import RunResult, WorkerRunner

__all__ = [
    "ClaimCoordinator",
    "ClaimGranted",
    "ClaimLost",
    "ClaimTimeout",
    "GitHubClient",
    "GitHubConfig",
    "GitHubError",
    "IdentitySettings",
    "Issue",
    "IssueComment",
    "RepositoryConfig",
    "RunResult",
    "TranslatorSettings",
    "WorkerConfig",
    "WorkerRunner",
    "WorkerSettings",
]
