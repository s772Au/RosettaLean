"""Command-line surfaces: verifier, meta, translator and worker CLIs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from helpers import LEAN_MODULE, build_downstream_repo, manifest_text, write_repo

ROOT = Path(__file__).resolve().parents[1]


def test_verifier_manifest_cli(repo_root, capsys) -> None:
    from rosettalean_verifier.cli import main

    assert main(["manifest", "--config", str(repo_root / "spec" / "rosettalean.example.toml")]) == 0
    out = capsys.readouterr().out
    assert "manifest OK" in out
    assert main(["manifest", "--config", str(repo_root / "spec" / "rosettalean.example.toml"), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["manifest"]["project"]["name"] == "openpolymath"


def test_verifier_preflight_cli(repo_root, tmp_path, capsys) -> None:
    from rosettalean_verifier.cli import main

    benign = tmp_path / "ok.lean"
    benign.write_text("theorem ok : True := trivial\n", encoding="utf-8")
    assert main(["preflight", str(benign)]) == 0
    malicious = tmp_path / "bad.lean"
    malicious.write_text("theorem bad : True := by sorry\n", encoding="utf-8")
    assert main(["preflight", str(malicious)]) == 2
    assert "sorry" in capsys.readouterr().out


def test_verifier_pairs_cli(tmp_path) -> None:
    from rosettalean_verifier.cli import main

    root = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    assert main(["pairs", "--root", str(root)]) == 2


def test_verifier_schema_cli(repo_root, tmp_path, capsys) -> None:
    from rosettalean_verifier.cli import main

    dag = repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json"
    schema = repo_root / "spec" / "schemas" / "dag.schema.json"
    assert main(["schema", str(schema), str(dag)]) == 0
    broken = tmp_path / "broken.json"
    payload = json.loads(dag.read_text(encoding="utf-8"))
    payload["metrics"]["node_count"] = 0
    broken.write_text(json.dumps(payload), encoding="utf-8")
    assert main(["schema", str(schema), str(broken)]) == 2


def test_meta_cli_extract_score_and_preview(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    fixture = build_downstream_repo(tmp_path)
    dag_path = tmp_path / "dag.json"
    assert (
        main(
            [
                "extract",
                "--root",
                str(fixture.path),
                "--file",
                "theorems/number_theory/primes.lean",
                "--name",
                "OpenPolymath.NumberTheory.exists_prime_gt",
                "--backend",
                "source",
                "--out-dag",
                str(dag_path),
                "--out-tree",
                str(tmp_path / "tree.json"),
            ]
        )
        == 0
    )
    assert dag_path.is_file()
    capsys.readouterr()
    assert main(["validate", str(dag_path)]) == 0
    capsys.readouterr()
    assert (
        main(
            [
                "score",
                "--dag",
                str(dag_path),
                "--root",
                str(fixture.path),
                "--author-name",
                "Ada Lovelace",
                "--author-email",
                "ada@example.com",
                "--joint-attribution",
                "The OpenPolymath Collaboration",
                "--frontmatter-out",
                str(tmp_path / "contributors.json"),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Ada Lovelace" in out
    assert "OpenPolymath Collaboration" in out
    payload_path = tmp_path / "score.json"
    assert (
        main(
            [
                "score",
                "--dag",
                str(dag_path),
                "--root",
                str(fixture.path),
                "--author-name",
                "Ada Lovelace",
                "--author-email",
                "ada@example.com",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    assert main(["sbom", "--dag", str(dag_path)]) == 0
    capsys.readouterr()
    assert main(["info", "--dag", str(dag_path)]) == 0
    capsys.readouterr()
    assert (
        main(["preview", "--head", str(payload_path), "--head-dag", str(dag_path), "--out", str(tmp_path / "preview.md")])
        == 0
    )
    assert "Attribution" in (tmp_path / "preview.md").read_text(encoding="utf-8")


def test_translator_cli_build_index_alignment_and_informalize(tmp_path, repo_root, capsys) -> None:
    from rosettalean_translator.cli import main

    fixture = build_downstream_repo(tmp_path)
    index_path = tmp_path / "index.jsonl"
    assert main(["build-index", "--root", str(fixture.path), "--out", str(index_path)]) == 0
    assert index_path.is_file()
    capsys.readouterr()
    assert (
        main(
            [
                "alignment",
                "--statement",
                "for every n there is a prime greater than n",
                "--index",
                str(index_path),
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert "reuse" in payload
    assert (
        main(
            [
                "informalize",
                "--lean",
                str(repo_root / "spec" / "examples" / "theorems" / "number_theory" / "infinitude_of_primes.lean"),
                "--lean-name",
                "OpenPolymath.NumberTheory.infinitude_of_primes",
                "--dag",
                str(repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json"),
                "--out",
                str(tmp_path / "narrative.md"),
            ]
        )
        == 0
    )
    narrative = (tmp_path / "narrative.md").read_text(encoding="utf-8")
    assert "## Proof idea" in narrative


def test_translator_cli_rejects_bad_provider_config(monkeypatch, tmp_path) -> None:
    from rosettalean_translator.cli import main

    for variable in (
        "ROSETTALEAN_BASE_URL",
        "ROSETTALEAN_API_KEY",
        "ROSETTALEAN_REASONING_MODEL",
        "ROSETTALEAN_EXECUTION_MODEL",
    ):
        monkeypatch.delenv(variable, raising=False)
    context = Path(tmp_path).joinpath("ctx.lean")
    context.write_text("theorem X.y : True := by sorry\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(
            [
                "formalize",
                "--theorem-id",
                "t",
                "--lean-name",
                "X.y",
                "--statement",
                "s",
                "--lean-file",
                "a.lean",
                "--context",
                str(context),
            ]
        )


def test_worker_init_writes_config(tmp_path, capsys) -> None:
    from rosettalean_worker.cli import main

    config_path = tmp_path / "worker.toml"
    assert (
        main(
            [
                "--config",
                str(config_path),
                "init",
                "--token",
                "ghp_test",
                "--login",
                "alice",
                "--owner",
                "OpenPolymath",
                "--repo",
                "openpolymath",
                "--model",
                "executor",
                "--base-url",
                "http://localhost:11434/v1",
                "--email",
                "alice@example.com",
            ]
        )
        == 0
    )
    assert config_path.is_file()
    text = config_path.read_text(encoding="utf-8")
    assert "ghp_test" in text
    assert "[translator]" in text
    assert "execution_model" in text


def test_worker_verify_local_cli(tmp_path, capsys) -> None:
    from rosettalean_worker.cli import main

    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    assert (
        main(
            [
                "verify-local",
                "--repo",
                str(root),
                "--allow-local-sandbox",
                "--skip-compile",
            ]
        )
        == 0
    )
    assert "admission" in capsys.readouterr().out


def test_worker_status_cli_offline(tmp_path, capsys) -> None:
    from rosettalean_worker.cli import main

    config_path = tmp_path / "worker.toml"
    assert (
        main(
            [
                "--config",
                str(config_path),
                "init",
                "--token",
                "ghp_test",
                "--login",
                "alice",
                "--owner",
                "OpenPolymath",
                "--repo",
                "openpolymath",
                "--model",
                "executor",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["--config", str(config_path), "status", "--no-network"]) == 0
    out = capsys.readouterr().out
    assert "ghp_test" not in out
    assert '"token": "***"' in out
