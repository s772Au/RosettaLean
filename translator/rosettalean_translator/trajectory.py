"""Append-only JSONL trajectories.

A trajectory is the durable evidence that a formalisation was not magic: it
records retrieval, every prompt/completion pair, every preflight and compile
result, and every repair round. The paired Markdown records its sha256 so a
reviewer can verify the narrative and the proof come from the same run.

Format (one JSON object per line, first line is the header):

    {"kind": "trajectory_header", "schema_version": "1.0", "id": ..., "created_at": ...,
     "task": {"type": "nl2lean", ...}}
    {"kind": "event", "seq": 0, "ts": ..., "event": "retrieval", "data": {...}}
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_FIELD_CHARS = 8000


class TrajectoryError(ValueError):
    """Raised when a trajectory file violates the record schema."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _trim(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
        return value[:MAX_FIELD_CHARS] + f"...<truncated {len(value) - MAX_FIELD_CHARS} chars>"
    if isinstance(value, dict):
        return {str(k): _trim(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trim(v) for v in value]
    return value


@dataclass
class TrajectoryHeader:
    id: str
    task: dict[str, Any]
    created_at: str = field(default_factory=utc_now)
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "trajectory_header",
            "schema_version": self.schema_version,
            "id": self.id,
            "created_at": self.created_at,
            "task": self.task,
        }


class TrajectoryWriter:
    """Write one trajectory JSONL file."""

    def __init__(
        self,
        path: str | Path,
        *,
        trajectory_id: str,
        task: dict[str, Any],
        provider: str | None = None,
        models: dict[str, str] | None = None,
        created_at: str | None = None,
        truncate: bool = True,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("w", encoding="utf-8", newline="\n")
        self._seq = 0
        self._closed = False
        task_payload = dict(task)
        if provider:
            task_payload.setdefault("provider", provider)
        if models:
            task_payload.setdefault("models", models)
        self.header = TrajectoryHeader(id=trajectory_id, task=task_payload, created_at=created_at or utc_now())
        self._write_line(self.header.to_dict(), truncate=False)

    # -- writing -----------------------------------------------------------
    def _write_line(self, payload: dict[str, Any], *, truncate: bool = True) -> None:
        if self._closed:
            raise TrajectoryError("trajectory already closed")
        line = json.dumps(_trim(payload) if truncate else payload, ensure_ascii=False, sort_keys=True)
        self._handle.write(line + "\n")
        self._handle.flush()

    def event(self, name: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {
            "kind": "event",
            "seq": self._seq,
            "ts": utc_now(),
            "event": name,
            "data": data or {},
        }
        self._seq += 1
        self._write_line(record)
        return record

    def close(self) -> None:
        if not self._closed:
            self._handle.flush()
            self._handle.close()
            self._closed = True

    def __enter__(self) -> "TrajectoryWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- digest ------------------------------------------------------------
    def bytes(self) -> bytes:
        self._handle.flush()
        return self.path.read_bytes()

    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.bytes()).hexdigest()

    @property
    def seq(self) -> int:
        return self._seq


def read_trajectory(path: str | Path) -> tuple[TrajectoryHeader, list[dict[str, Any]]]:
    """Read and validate a trajectory file."""
    records: list[dict[str, Any]] = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise TrajectoryError(f"{path}:{number}: invalid JSON: {exc}") from exc
    if not records:
        raise TrajectoryError(f"{path}: empty trajectory")
    head = records[0]
    if head.get("kind") != "trajectory_header":
        raise TrajectoryError(f"{path}: first record must be a trajectory_header")
    header = TrajectoryHeader(
        id=str(head.get("id", "")),
        task=dict(head.get("task") or {}),
        created_at=str(head.get("created_at", "")),
        schema_version=str(head.get("schema_version", "1.0")),
    )
    events = records[1:]
    for idx, event in enumerate(events):
        if event.get("kind") != "event":
            raise TrajectoryError(f"{path}: record {idx + 2} is not an event")
        if event.get("seq") != idx:
            raise TrajectoryError(f"{path}: event {idx} has seq {event.get('seq')!r}, expected {idx}")
    return header, events


@dataclass
class TrajectorySummary:
    id: str
    events: dict[str, int]
    repairs: int
    alignment_reuse: int
    new_definitions: list[str]
    compile_attempts: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "events": self.events,
            "repairs": self.repairs,
            "alignment_reuse": self.alignment_reuse,
            "new_definitions": self.new_definitions,
            "compile_attempts": self.compile_attempts,
            "sha256": self.sha256,
        }


def summarize_trajectory(path: str | Path) -> TrajectorySummary:
    """Summarise a trajectory for the PR body."""
    header, events = read_trajectory(path)
    counts: dict[str, int] = {}
    reuse = 0
    new_definitions: list[str] = []
    compile_attempts = 0
    for event in events:
        name = str(event.get("event", ""))
        counts[name] = counts.get(name, 0) + 1
        data = event.get("data") or {}
        if name == "alignment":
            reuse = max(reuse, len(data.get("reuse") or []))
            new_definitions = list(data.get("new_definitions") or [])
        if name == "compile":
            compile_attempts += 1
    digest = "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return TrajectorySummary(
        id=header.id,
        events=counts,
        repairs=counts.get("repair", 0),
        alignment_reuse=reuse,
        new_definitions=new_definitions,
        compile_attempts=compile_attempts,
        sha256=digest,
    )


__all__ = [
    "MAX_FIELD_CHARS",
    "TrajectoryError",
    "TrajectoryHeader",
    "TrajectorySummary",
    "TrajectoryWriter",
    "read_trajectory",
    "summarize_trajectory",
    "utc_now",
]
