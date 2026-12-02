"""Test bootstrap: make the monorepo packages importable without installation."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for package_dir in ("verifier", "translator", "worker", "lean_meta", "tests"):
    candidate = ROOT / package_dir
    if candidate.is_dir() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture()
def spec_dir(repo_root: Path) -> Path:
    return repo_root / "spec"
