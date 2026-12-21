"""Load, default and validate `rosettalean.toml`.

The manifest is the only place where a downstream repository states policy, so
this module is strict: unknown keys are rejected (schema `additionalProperties:
false`), weights must sum to one, and the resolved values are made available as
plain attributes for the rest of the toolchain.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .schema import SchemaError, check_schema, validate

DEFAULT_PROTECTED_PATTERNS: tuple[str, ...] = (
    ".github/**",
    "lakefile.toml",
    "lakefile.lean",
    "lake-manifest.json",
    "lean-toolchain",
    "rosettalean.toml",
)

WEIGHT_TOLERANCE = 0.01


class ManifestError(ValueError):
    """Raised when a manifest is missing, malformed or semantically inconsistent."""


@dataclass(frozen=True)
class AttributionWeights:
    direct_reference: float
    compression: float
    depth: float
    reuse: float

    def as_dict(self) -> dict[str, float]:
        return {
            "direct_reference": self.direct_reference,
            "compression": self.compression,
            "depth": self.depth,
            "reuse": self.reuse,
        }

    def total(self) -> float:
        return self.direct_reference + self.compression + self.depth + self.reuse


DEFAULT_WEIGHTS = AttributionWeights(0.25, 0.30, 0.20, 0.25)

_SCHEMA_CACHE: dict[Path, dict[str, Any]] = {}


def schema_path(name: str = "rosettalean.schema.json") -> Path:
    """Locate a protocol schema.

    Development checkouts use the canonical `spec/schemas/` directory; installed
    wheels fall back to the copies shipped inside the verifier package
    (`rosettalean_verifier/schemas/`). A test asserts the two copies are identical.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "spec" / "schemas" / name
        if candidate.is_file():
            return candidate
    packaged = here.parent / "schemas" / name
    if packaged.is_file():
        return packaged
    raise ManifestError(f"cannot locate protocol schema {name!r} (repository layout broken)")


def load_schema(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else schema_path()
    if target not in _SCHEMA_CACHE:
        import json

        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        check_schema(data)
        _SCHEMA_CACHE[target] = data
    return _SCHEMA_CACHE[target]


def _apply_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    raw = _deepcopy(raw)
    raw.setdefault("schema_version", "1.0")
    project = raw.setdefault("project", {})
    project.setdefault("license", "Apache-2.0")
    lean = raw.setdefault("lean", {})
    lean.setdefault("lakefile", "lakefile.toml")
    paths = raw.setdefault("paths", {})
    paths.setdefault("trajectory_root", "trajectories")
    paths.setdefault("dag_root", "dag")
    paths.setdefault("registration_files", ["theorems.lean", "OpenPolymath.lean"])
    claims = raw.setdefault("claims", {})
    claims.setdefault("ttl_hours", 2)
    claims.setdefault("max_active_claims_per_user", 3)
    claims.setdefault("trusted_claim_bots", ["github-actions[bot]"])
    rsi = raw.setdefault("rsi", {})
    rsi.setdefault("applies_to_labels", ["task:conjecture-rsi", "task:refactor-compress"])
    rsi.setdefault("compression_metric", "ast_statement_ratio")
    rsi.setdefault("min_compression_gain", 0.15)
    rsi.setdefault("require_cross_branch_bridge", True)
    rsi.setdefault("max_human_anchor_distance", 2)
    rsi.setdefault("trivial_identity_policy", "fold")
    collab = raw.setdefault("collaboration", {})
    collab.setdefault("claim_timeout_hours", 2)
    collab.setdefault("claim_label", "claimed")
    collab.setdefault("open_label", "status:open")
    collab.setdefault("verified_label", "status:verified")
    collab.setdefault("require_maintainer_for_protected_files", True)
    collab.setdefault("maintainer_handles", [])
    if "protected_files" not in collab:
        collab["protected_files"] = list(DEFAULT_PROTECTED_PATTERNS)
    else:
        # spec/security.md §2.3: the built-in paths are always protected and
        # collaboration.protected_files adds extra globs; an explicit list can
        # never replace (weaken) the built-in set. Leave malformed values for
        # schema validation to reject unchanged.
        configured = collab["protected_files"]
        if isinstance(configured, list) and configured and all(isinstance(pattern, str) for pattern in configured):
            collab["protected_files"] = list(dict.fromkeys([*DEFAULT_PROTECTED_PATTERNS, *configured]))
    attribution = raw.setdefault("attribution", {})
    attribution.setdefault("weights", DEFAULT_WEIGHTS.as_dict())
    attribution.setdefault("max_proof_nodes", 250000)
    attribution.setdefault("min_score", 1.0)
    attribution.setdefault("round_decimals", 2)
    attribution.setdefault("include_joint_attribution", True)
    verifier = raw.setdefault("verifier", {})
    verifier.setdefault("compile_timeout_seconds", 900)
    verifier.setdefault("memory_limit", "8g")
    verifier.setdefault("cpu_limit", 2.0)
    verifier.setdefault("pids_limit", 256)
    verifier.setdefault("docker_image", "rosettalean/verifier:0.1.0")
    worker = raw.setdefault("worker", {})
    worker.setdefault("poll_interval_seconds", 30)
    worker.setdefault("poll_timeout_seconds", 900)
    worker.setdefault("max_repair_rounds", 3)
    return raw


def _deepcopy(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _deepcopy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deepcopy(v) for v in value]
    return value


@dataclass(frozen=True)
class Manifest:
    """Resolved manifest values used across the toolchain."""

    source_path: Path
    raw: dict[str, Any] = field(repr=False)

    # -- constructors ------------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any], *, source_path: Path | None = None) -> "Manifest":
        resolved = _apply_defaults(data)
        schema = load_schema()
        errors = validate(resolved, schema)
        if errors:
            raise ManifestError("rosettalean.toml failed schema validation:\n  " + "\n  ".join(errors))
        weights = AttributionWeights(**resolved["attribution"]["weights"])
        if abs(weights.total() - 1.0) > WEIGHT_TOLERANCE:
            raise ManifestError(
                f"attribution weights must sum to 1.0 (got {weights.total():.4f}); see [attribution.weights]"
            )
        if resolved["paths"]["theorems_root"] in (".", "..", "/"):
            raise ManifestError("paths.theorems_root must be a subdirectory of the repository")
        return cls(source_path=source_path or Path("rosettalean.toml"), raw=resolved)

    @classmethod
    def load(cls, path: str | Path) -> "Manifest":
        target = Path(path)
        if not target.is_file():
            raise ManifestError(f"manifest not found: {target}")
        try:
            with target.open("rb") as handle:
                data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ManifestError(f"{target}: invalid TOML: {exc}") from exc
        return cls.from_dict(data, source_path=target.resolve())

    @classmethod
    def find(cls, start: str | Path) -> "Manifest":
        for directory in [Path(start), *Path(start).resolve().parents]:
            candidate = directory / "rosettalean.toml"
            if candidate.is_file():
                return cls.load(candidate)
        raise ManifestError(f"no rosettalean.toml found at or above {start}")

    # -- convenience accessors --------------------------------------------
    @property
    def project_name(self) -> str:
        return self.raw["project"]["name"]

    @property
    def joint_attribution(self) -> str:
        return self.raw["project"]["joint_attribution"]

    @property
    def license(self) -> str:
        return self.raw["project"]["license"]

    @property
    def toolchain(self) -> str:
        return self.raw["lean"]["toolchain"]

    @property
    def lakefile(self) -> str:
        return self.raw["lean"]["lakefile"]

    @property
    def theorems_root(self) -> str:
        return self.raw["paths"]["theorems_root"].strip("/")

    @property
    def trajectory_root(self) -> str:
        return self.raw["paths"]["trajectory_root"].strip("/")

    @property
    def dag_root(self) -> str:
        return self.raw["paths"]["dag_root"].strip("/")

    @property
    def registration_files(self) -> list[str]:
        return [name.replace("\\", "/").strip("/") for name in self.raw["paths"].get("registration_files", [])]

    def is_registration_file(self, path: str) -> bool:
        normalized = path.replace("\\", "/").strip("/")
        return normalized in self.registration_files

    @property
    def claims_settings(self) -> dict[str, Any]:
        return dict(self.raw.get("claims", {}))

    @property
    def claim_timeout_hours(self) -> float:
        """Lease TTL; claims.ttl_hours is authoritative, collaboration is legacy."""
        claims = self.raw.get("claims", {})
        if "ttl_hours" in claims:
            return float(claims["ttl_hours"])
        return float(self.raw["collaboration"]["claim_timeout_hours"])

    @property
    def max_active_claims_per_user(self) -> int:
        return int(self.raw.get("claims", {}).get("max_active_claims_per_user", 3))

    @property
    def trusted_claim_bots(self) -> list[str]:
        bots = self.raw.get("claims", {}).get("trusted_claim_bots", ["github-actions[bot]"])
        return [str(bot).strip() for bot in bots if str(bot).strip()]

    @property
    def compression_metric(self) -> str:
        return str(self.rsi_settings.get("compression_metric", "ast_statement_ratio"))

    @property
    def rsi_applies_to_labels(self) -> list[str]:
        labels = self.rsi_settings.get("applies_to_labels", ["task:conjecture-rsi", "task:refactor-compress"])
        return [str(label).strip() for label in labels if str(label).strip()]

    @property
    def rsi_settings(self) -> dict[str, Any]:
        return dict(self.raw.get("rsi", {}))

    @property
    def min_compression_gain(self) -> float:
        return float(self.rsi_settings.get("min_compression_gain", 0.15))

    @property
    def require_cross_branch_bridge(self) -> bool:
        return bool(self.rsi_settings.get("require_cross_branch_bridge", True))

    @property
    def max_human_anchor_distance(self) -> int:
        return int(self.rsi_settings.get("max_human_anchor_distance", 2))

    @property
    def trivial_identity_policy(self) -> str:
        return str(self.rsi_settings.get("trivial_identity_policy", "fold"))

    @property
    def claim_label(self) -> str:
        return self.raw["collaboration"]["claim_label"]

    @property
    def open_label(self) -> str:
        return self.raw["collaboration"]["open_label"]

    @property
    def verified_label(self) -> str:
        return self.raw["collaboration"]["verified_label"]

    @property
    def protected_files(self) -> list[str]:
        return list(self.raw["collaboration"]["protected_files"])

    @property
    def maintainer_handles(self) -> list[str]:
        return list(self.raw["collaboration"]["maintainer_handles"])

    @property
    def require_maintainer_for_protected_files(self) -> bool:
        return bool(self.raw["collaboration"]["require_maintainer_for_protected_files"])

    @property
    def weights(self) -> AttributionWeights:
        return AttributionWeights(**self.raw["attribution"]["weights"])

    @property
    def max_proof_nodes(self) -> int:
        return int(self.raw["attribution"]["max_proof_nodes"])

    @property
    def min_score(self) -> float:
        return float(self.raw["attribution"]["min_score"])

    @property
    def round_decimals(self) -> int:
        return int(self.raw["attribution"]["round_decimals"])

    @property
    def include_joint_attribution(self) -> bool:
        return bool(self.raw["attribution"]["include_joint_attribution"])

    @property
    def verifier_settings(self) -> dict[str, Any]:
        return dict(self.raw["verifier"])

    @property
    def worker_settings(self) -> dict[str, Any]:
        return dict(self.raw["worker"])

    def rule_set(self):
        """Build the admission RuleSet from the manifest.

        The default rules are data; downstream repositories extend them through
        the [verifier] table (forbidden identifiers/namespaces/attributes/imports,
        shadowed names, disabled rule ids) without patching the verifier.
        """
        from .rules import RuleSet

        settings = self.verifier_settings

        def _tuple(key: str) -> tuple[str, ...]:
            value = settings.get(key) or []
            return tuple(str(item).strip() for item in value if str(item).strip())

        return RuleSet(
            extra_forbidden_identifiers=_tuple("forbidden_identifiers"),
            extra_forbidden_namespaces=_tuple("forbidden_namespaces"),
            extra_forbidden_attributes=_tuple("forbidden_attributes"),
            extra_forbidden_import_prefixes=_tuple("forbidden_import_prefixes"),
            extra_shadowed_names=_tuple("shadowed_names"),
            disabled_rule_ids=_tuple("disabled_rule_ids"),
        )

    def is_maintainer(self, handle: str) -> bool:
        lowered = handle.casefold().lstrip("@")
        return any(lowered == h.casefold().lstrip("@") for h in self.maintainer_handles)

    def to_json(self) -> str:
        import json

        return json.dumps(self.raw, indent=2, sort_keys=True, ensure_ascii=False)


def load_manifest(path: str | Path) -> Manifest:
    return Manifest.load(path)


__all__ = [
    "AttributionWeights",
    "DEFAULT_PROTECTED_PATTERNS",
    "DEFAULT_WEIGHTS",
    "Manifest",
    "ManifestError",
    "SchemaError",
    "load_manifest",
    "load_schema",
    "schema_path",
]
