"""Unit tests for the Lean driver's path handling, cache and degraded modes."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rosettalean_meta import driver
from rosettalean_meta.driver import LeanMetaError, LeanMetaUnavailable, kernel_type_signature, module_name_for

ROOT = Path(__file__).resolve().parents[1]


def test_module_name_for_various_paths() -> None:
    assert module_name_for("theorems/x/y.lean") == "theorems.x.y"
    assert module_name_for("theorems\\x\\y.lean") == "theorems.x.y"
    assert module_name_for("/theorems/x/y.lean") == "theorems.x.y"
    with pytest.raises(ValueError):
        module_name_for("theorems/x/y.md")


def test_lean_string_normalises_windows_paths() -> None:
    # A raw Windows path inside a Lean string literal would be parsed as an escape
    # sequence (the red-team report flagged driver.py:217-219).
    assert driver._lean_string("C:\\Users\\x\\dag.json") == "C:/Users/x/dag.json"
    assert driver._lean_string('C:\\tmp\\out"x.json') == 'C:/tmp/out\\"x.json'


def test_module_name_and_lean_string_agree_on_forward_slashes() -> None:
    assert "\\" not in driver._lean_string(str(ROOT / "theorems" / "x" / "y.lean"))


def test_ensure_lean_meta_degrades_when_lake_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(driver, "lean_available", lambda: False)
    with pytest.raises(LeanMetaUnavailable, match="lake is not installed"):
        driver.ensure_lean_meta()


def test_kernel_type_signature_degrades_when_lake_is_missing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(driver, "lean_available", lambda: False)
    with pytest.raises(LeanMetaUnavailable):
        kernel_type_signature(tmp_path, "X.lean", "theorem X.foo : True := trivial\n", "X.foo")


def test_package_fingerprint_tracks_source_and_toolchain(tmp_path) -> None:
    package = tmp_path / "lean_meta"
    shutil.copytree(
        ROOT / "lean_meta",
        package,
        ignore=shutil.ignore_patterns(".lake", "__pycache__"),
    )
    first = driver._package_fingerprint(package, "leanprover/lean4:v4.36.0")
    second = driver._package_fingerprint(package, "leanprover/lean4:v4.36.0")
    assert first == second
    with (package / "RosettaLeanMeta" / "Basic.lean").open("a", encoding="utf-8") as handle:
        handle.write("\n-- fingerprint change\n")
    changed = driver._package_fingerprint(package, "leanprover/lean4:v4.36.0")
    assert changed != first
    bumped = driver._package_fingerprint(package, "leanprover/lean4:v4.36.1")
    assert bumped != changed


def test_extract_artifacts_source_backend_does_not_need_lake(tmp_path, monkeypatch) -> None:
    from rosettalean_meta.driver import extract_artifacts

    monkeypatch.setattr(driver, "lean_available", lambda: False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "theorems").mkdir()
    (repo / "theorems" / "x").mkdir()
    (repo / "theorems" / "x" / "y.lean").write_text(
        "namespace X\ntheorem foo (n : Nat) : n = n := rfl\nend X\n", encoding="utf-8"
    )
    result = extract_artifacts(
        root=repo,
        lean_file="theorems/x/y.lean",
        lean_name="X.foo",
        backend="source",
    )
    assert result.backend == "source-heuristic"
    assert result.dag["target"]["name"] == "X.foo"


def test_cache_root_can_be_overridden(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(driver, "CACHE_ROOT", tmp_path / "cache")
    assert driver.CACHE_ROOT == tmp_path / "cache"


def test_trusted_host_env_scrubs_tokens_and_proxies(monkeypatch) -> None:
    monkeypatch.setenv("ROSETTALEAN_GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk_secret")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:9")
    env = driver._trusted_env()
    assert "ROSETTALEAN_GITHUB_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
