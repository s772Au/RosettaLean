"""Round-3 red-team close-out regression suite."""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BT = chr(96)


def _entrypoint_module():
    path = ROOT / "verifier" / "docker" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rosettalean_entrypoint_round3", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _action_script(name):
    scripts = ROOT / "action" / "scripts"
    if str(scripts) not in __import__("sys").path:
        __import__("sys").path.insert(0, str(scripts))
    return importlib.import_module(name)


def _sandbox_module():
    return importlib.import_module("rosettalean_verifier.sandbox")


# --------------------------------------------------------------------------- #
# P0-A: symlink policy, sorry regex, git safe.directory, permissions, memory
# --------------------------------------------------------------------------- #
def test_find_symlink_allows_official_lake_cache_but_not_source_or_lake_links(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    root = tmp_path / "src"
    (root / "src").mkdir(parents=True)
    (root / "src" / "evil.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    (root / ".lake" / "packages" / "batteries" / "docs").mkdir(parents=True)
    (root / ".lake" / "build").mkdir(parents=True)

    links: set[str] = set()

    def fake_islink(path):
        return str(Path(path)).replace("\\", "/") in links

    monkeypatch.setattr(entrypoint.os.path, "islink", fake_islink)
    links.add(str(root / ".lake" / "packages" / "batteries" / "docs" / "README.md").replace("\\", "/"))
    assert entrypoint._find_symlink(str(root)) is None
    link = root / "src" / "evil.lean"
    links.add(str(link).replace("\\", "/"))
    assert Path(entrypoint._find_symlink(str(root)) or "").as_posix() == "src/evil.lean"
    links.remove(str(link).replace("\\", "/"))
    links.add(str(root / ".lake").replace("\\", "/"))
    assert entrypoint._find_symlink(str(root)) == ".lake"
    links.remove(str(root / ".lake").replace("\\", "/"))
    links.add(str(root / ".lake" / "packages").replace("\\", "/"))
    assert entrypoint._find_symlink(str(root)) == ".lake/packages"


def test_sorry_regex_matches_backtick_lean_436_format() -> None:
    sandbox = _sandbox_module()
    entrypoint = _entrypoint_module()
    samples = [
        "declaration uses " + BT + "sorry" + BT,
        "declaration uses 'sorry'",
        'declaration uses "sorry"',
    ]
    for sample in samples:
        assert sandbox.SORRY_WARNING_RE.search(sample)
        assert entrypoint.SORRY_WARNING_RE.search(sample)
    assert sandbox.SORRY_WARNING_RE.search("declaration uses sorry") is None


def test_container_environment_has_git_safe_directory() -> None:
    sandbox = _sandbox_module()
    config = sandbox.SandboxConfig(image="rosettalean/verifier:test")
    argv = sandbox.DockerSandbox(config).build_argv("/tmp/repo", ["x.lean"])
    assert "GIT_CONFIG_COUNT=1" in argv
    assert "GIT_CONFIG_KEY_0=safe.directory" in argv
    assert "GIT_CONFIG_VALUE_0=*" in argv
    extract = sandbox.DockerSandbox(config).build_extract_argv(
        "/tmp/repo", ["probe.lean"], out_dir="/tmp/out", meta_lib_dir=None
    )
    assert "GIT_CONFIG_KEY_0=safe.directory" in " ".join(extract)
    assert "/deps/lean_meta" not in " ".join(extract)


def test_sandbox_uses_image_meta_when_no_host_lake(tmp_path, monkeypatch) -> None:
    from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline
    from rosettalean_verifier.manifest import Manifest

    import rosettalean_meta.driver as meta_driver
    from helpers import LEAN_MODULE, LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo

    seen = {"meta_lib_dir": "sentinel"}

    class FakeDocker:
        network_enforced = True

        def available(self) -> bool:
            return True

        def kernel_type_signature(self, repo_root, relative, source, name, *, meta_lib_dir=None, timeout=None):
            seen["meta_lib_dir"] = meta_lib_dir
            return {"k": "const", "n": "Nat"}

        def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
            return _sandbox_module().CompileResult(
                ok=True, exit_code=0, stdout="", stderr="", duration_s=0.01,
                diagnostics=[], backend="docker-fake", network_enforced=True,
            )

    def no_meta():
        raise meta_driver.LeanMetaUnavailable("lake is not installed")

    monkeypatch.setattr(meta_driver, "ensure_lean_meta", no_meta)
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    commit_all(repo, "base")
    (repo / "theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    manifest = Manifest.load(repo / "rosettalean.toml")
    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text=unified_diff("theorems/number_theory/primes.lean", LEAN_MODULE, LEAN_MODULE_PROVED),
            base_rev="HEAD",
            changed_files=["theorems/number_theory/primes.lean"],
            strict=False,
            compiler=FakeDocker(),
            require_kernel_types=True,
        )
    )
    report = pipeline.run()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert kernel.details["kernel_types"] == "checked"
    assert seen["meta_lib_dir"] is None


def test_olean_permission_error_has_actionable_hint() -> None:
    sandbox = _sandbox_module()
    entrypoint = _entrypoint_module()
    output = "error: cannot read file '.lake/build/lib/lean/Mathlib/X.olean': Permission denied"
    assert "chmod -R a+rX .lake" in sandbox._permission_hint(output)
    assert "chmod -R a+rX .lake" in entrypoint._permission_hint(
        [{"stdout": "", "stderr": output}]
    )
    assert sandbox._permission_hint("error: unknown identifier") == ""


def test_default_memory_limit_is_8g() -> None:
    sandbox = _sandbox_module()
    assert sandbox.SandboxConfig().memory_limit == "8g"
    example = (ROOT / "spec" / "rosettalean.example.toml").read_text(encoding="utf-8")
    assert 'memory_limit = "8g"' in example
    schema = (ROOT / "spec" / "schemas" / "rosettalean.schema.json").read_text(encoding="utf-8")
    assert '"default": "8g"' in schema


# --------------------------------------------------------------------------- #
# P1-B: image-baked RosettaLeanMeta / root build context
# --------------------------------------------------------------------------- #
def test_dockerfile_bakes_rosettalean_meta_and_uses_root_context() -> None:
    text = (ROOT / "verifier" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY lean_meta/ /opt/rosettalean_meta" in text
    assert "lake build RosettaLeanMeta" in text
    assert "chmod -R a+rX /opt/rosettalean_meta" in text
    assert "COPY verifier/docker/entrypoint.py" in text
    assert "COPY docker/entrypoint.py" not in text
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".git" in dockerignore
    action = (ROOT / "action" / "action.yml").read_text(encoding="utf-8")
    assert "-f \"$ACTION_PATH/../verifier/Dockerfile\"" in action
    assert "\"$ACTION_PATH/..\"" in action


# --------------------------------------------------------------------------- #
# P1-A: RSI labels and linked issues
# --------------------------------------------------------------------------- #
def test_linked_issue_labels_drive_rsi_scope(monkeypatch) -> None:
    attribution = _action_script("attribution")
    calls: list[list[int]] = []

    def fake_fetch(numbers):
        calls.append(list(numbers))
        return ["task:conjecture-rsi"]

    monkeypatch.setattr(attribution, "_fetch_issue_labels", fake_fetch)
    monkeypatch.setenv("PR_BODY", "This PR Closes #42 and fixes #43. Resolves #42")
    monkeypatch.setenv("PR_LABELS", "[]")
    monkeypatch.delenv("ISSUE_LABELS", raising=False)
    labels = attribution._event_labels()
    assert calls == [[42, 43]]
    assert "task:conjecture-rsi" in labels


def test_linked_issue_regex_parsing() -> None:
    attribution = _action_script("attribution")
    assert attribution._linked_issue_numbers("Closes #7") == [7]
    assert attribution._linked_issue_numbers("fixes #8, resolves #9") == [8, 9]
    assert attribution._linked_issue_numbers("closes nothing") == []


def test_manifest_and_schema_default_to_task_labels() -> None:
    schema = json.loads((ROOT / "spec" / "schemas" / "rosettalean.schema.json").read_text(encoding="utf-8"))
    labels = schema["properties"]["rsi"]["properties"]["applies_to_labels"]["default"]
    assert labels == ["task:conjecture-rsi", "task:refactor-compress"]
    example = (ROOT / "spec" / "rosettalean.example.toml").read_text(encoding="utf-8")
    assert "task:conjecture-rsi" in example


# --------------------------------------------------------------------------- #
# P1-C: trajectory merge and five-column AUTHORS
# --------------------------------------------------------------------------- #
def _verified_doc(theorem_id: str, lean_file: str) -> str:
    return (
        "---\n"
        'schema_version: "1.0"\n'
        f"id: {theorem_id}\n"
        'title: "Demo"\n'
        "domain: demo\n"
        f"lean_file: {lean_file}\n"
        "status: verified\n"
        'source_ref: "test"\n'
        "dependencies: []\n"
        "contributors: []\n"
        'joint_attribution: "The Collaboration"\n'
        'trajectory_hash: ""\n'
        'dag_hash: ""\n'
        "---\n\n# Demo\n"
    )


def test_trajectory_index_merges_without_erasing_history(tmp_path, monkeypatch) -> None:
    sync = _action_script("attribution_sync")
    root = tmp_path / "repo"
    (root / "theorems" / "demo").mkdir(parents=True)
    (root / "theorems" / "demo" / "a.lean").write_text("theorem a : True := trivial\n", encoding="utf-8")
    (root / "theorems" / "demo" / "a.md").write_text(
        _verified_doc("demo.a", "theorems/demo/a.lean"), encoding="utf-8"
    )
    (root / "theorems" / "demo" / "b.lean").write_text("theorem b : True := trivial\n", encoding="utf-8")
    (root / "theorems" / "demo" / "b.md").write_text(
        _verified_doc("demo.b", "theorems/demo/b.lean"), encoding="utf-8"
    )
    (root / "trajectories").mkdir()
    index = root / "trajectories" / "index.toml"
    index.write_text(
        "# RosettaLean trajectory index\n\n"
        "# rosettalean:index:start\n"
        "[[trajectory]]\n"
        'theorem_file = "theorems/demo/a.lean"\n'
        'path = "trajectories/demo/a.jsonl"\n'
        'sha256 = "sha256:historical"\n'
        'dag_hash = "historical-dag"\n'
        'status = "verified"\n'
        "# rosettalean:index:end\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync, "ROOT", root)
    manifest = type("Manifest", (), {"theorems_root": "theorems", "trajectory_root": "trajectories"})()
    processed = [{"lean_file": "theorems/demo/b.lean", "dag": {"target": {"name": "b"}}}]
    sync._write_trajectory_index(processed, manifest, "2026-01-01T00:00:00Z")
    text = index.read_text(encoding="utf-8")
    assert text.count("[[trajectory]]") == 2
    assert 'theorem_file = "theorems/demo/a.lean"' in text
    assert 'theorem_file = "theorems/demo/b.lean"' in text
    assert 'sha256 = "sha256:historical"' in text


def test_authors_block_keeps_five_columns() -> None:
    sync = _action_script("attribution_sync")
    block = sync._render_authors_block(
        [{"name": "Ada Lovelace", "handle": "ada", "score": 52.63, "pairs": 2}],
        "The Collaboration",
    )
    header = block.splitlines()[0]
    assert "Rank" in header and "Contributor" in header and "Role / Identity" in header
    assert "Cumulative Score" in header and "Verified Theorems" in header
    row = block.splitlines()[2]
    assert row.count("|") == 6
    assert "ada" in row and "52.63" in row and "2" in row


# --------------------------------------------------------------------------- #
# P2: host elan pin and issue form mapping
# --------------------------------------------------------------------------- #
def test_action_host_elan_install_is_hash_pinned() -> None:
    action = (ROOT / "action" / "action.yml").read_text(encoding="utf-8")
    assert "raw.githubusercontent.com/leanprover/elan/master" not in action
    assert "ELAN_INIT_SHA256=a620ff1641616222c8d37c54845492004bb84d6877cdbc944dd65c1aa685bf53" in action
    assert "sha256sum -c -" in action
    assert "shasum -a 256" in action


def test_issue_form_human_source_mapping() -> None:
    import rosettalean_worker.runner as runner

    metadata = runner.parse_issue_metadata(
        "### Theorem id\n\npolymath.demo\n\n"
        "### Paired Lean file\n\ntheorems/demo.lean\n\n"
        "### Statement\n\nFor every n there is a prime greater than n.\n\n"
        "### Human source\n\nEuclid, Elements IX.20\n"
    )
    assert metadata["source_ref"] == "Euclid, Elements IX.20"


def test_action_wires_verify_attribution_and_permissions() -> None:
    action = (ROOT / "action" / "action.yml").read_text(encoding="utf-8")
    assert "VERIFY_ATTRIBUTION: ${{ inputs.verify-attribution }}" in action
    assert "chmod -R a+rX .lake" in action


def test_preflight_skips_non_lean_patches() -> None:
    from rosettalean_verifier.diff import parse_diff
    from rosettalean_verifier.preflight import check_patches

    md_diff = (
        "diff --git a/theorems/demo/cauchy_schwarz.md b/theorems/demo/cauchy_schwarz.md\n"
        "--- a/theorems/demo/cauchy_schwarz.md\n"
        "+++ b/theorems/demo/cauchy_schwarz.md\n"
        "@@ -1 +1,3 @@\n"
        " The proof was closed from a\n"
        "+declaration uses " + BT + "sorry" + BT + " and it originally quoted axiom/sorryAx.\n"
        "+The table below mentions axiom and sorry as history.\n"
    )
    lean_diff = (
        "diff --git a/theorems/demo/cauchy_schwarz.lean b/theorems/demo/cauchy_schwarz.lean\n"
        "--- a/theorems/demo/cauchy_schwarz.lean\n"
        "+++ b/theorems/demo/cauchy_schwarz.lean\n"
        "@@ -1 +1,2 @@\n"
        " theorem cauchy : True := by\n"
        "+  sorry\n"
    )
    md_report = check_patches(parse_diff(md_diff))
    assert md_report.ok is True
    assert md_report.violations == []
    assert md_report.files_scanned == []
    lean_report = check_patches(parse_diff(lean_diff))
    assert lean_report.ok is False
    assert any(violation.rule == "sorry" for violation in lean_report.violations)


def test_kernel_type_signature_allows_sorry_source(tmp_path, monkeypatch) -> None:
    sandbox_module = _sandbox_module()
    config = sandbox_module.SandboxConfig(image="rosettalean/verifier:test")
    sandbox = sandbox_module.DockerSandbox(config)
    seen = {}

    def fake_run_extraction(
        self,
        repo_root,
        probes,
        *,
        meta_lib_dir=None,
        seed_outputs=None,
        allow_sorry=False,
        timeout=None,
    ):
        seen["allow_sorry"] = allow_sorry
        output_name = None
        for text in probes.values():
            marker = "/out/"
            for token in text.split(marker):
                candidate = token.split('"')[0]
                if candidate.startswith("type_") and candidate.endswith(".json"):
                    output_name = candidate
        assert output_name is not None
        return sandbox_module.SandboxExtraction(
            ok=True,
            report={"ok": True},
            outputs={output_name: "{\"type\": {\"k\": \"const\", \"n\": \"Nat\"}}"},
            stdout="declaration uses " + BT + "sorry" + BT,
            stderr="",
            duration_s=0.01,
            error=None,
            commands=[],
        )

    monkeypatch.setattr(sandbox_module.DockerSandbox, "run_extraction", fake_run_extraction)
    source = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℚ) : True := by sorry\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    signature = sandbox.kernel_type_signature(
        tmp_path,
        "theorems/demo/cauchy_schwarz.lean",
        source,
        "OpenPolymath.SeedInequalities.cauchy_schwarz_two",
    )
    assert seen["allow_sorry"] is True
    assert signature == {"k": "const", "n": "Nat"}


def _cauchy_doc(status: str, body_extra: str = "") -> str:
    return (
        "---\n"
        'schema_version: "1.0"\n'
        "id: openpolymath.seed_inequalities.cauchy_schwarz\n"
        'title: "Cauchy-Schwarz (two variables)"\n'
        "domain: seed_inequalities\n"
        "lean_file: theorems/seed_inequalities/cauchy_schwarz.lean\n"
        f"status: {status}\n"
        'source_ref: "Cauchy, 1821"\n'
        "dependencies: []\n"
        "contributors:\n"
        "  - name: Ada Lovelace\n"
        "    score: 100.0\n"
        'joint_attribution: "The OpenPolymath Collaboration"\n'
        'trajectory_hash: "' + ('""' if status == "open_sorry" else "sha256:" + "0" * 64) + '"\n'
        'dag_hash: ""\n'
        'created_at: "2026-01-01T00:00:00Z"\n'
        'updated_at: "2026-01-01T00:00:00Z"\n'
        "---\n\n# Cauchy-Schwarz\n\n" + body_extra + "\n"
    )


def test_closing_cauchy_schwarz_passes_full_admission_with_md_edit(tmp_path, monkeypatch) -> None:
    from rosettalean_verifier.admission import run_admission
    from helpers import LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo

    lean_path = "theorems/seed_inequalities/cauchy_schwarz.lean"
    doc_path = "theorems/seed_inequalities/cauchy_schwarz.md"
    base_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℚ) : True := by\n"
        "  sorry\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    head_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℚ) : True := by\n"
        "  exact True.intro\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    root = write_repo(
        tmp_path / "repo",
        {
            lean_path: base_lean,
            doc_path: _cauchy_doc("open_sorry", "The base file was an open seed; the PR closes it."),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "open seed with sorry")
    (root / lean_path).write_text(head_lean, encoding="utf-8")
    (root / doc_path).write_text(
        _cauchy_doc(
            "verified",
            "The closure removes the historical " + BT + "sorry" + BT + " marker; "
            "axiom and sorryAx are mentioned only as history in this narrative table.",
        ),
        encoding="utf-8",
    )
    commit_all(root, "close cauchy_schwarz")
    diff_text = unified_diff(lean_path, base_lean, head_lean) + unified_diff(
        doc_path,
        _cauchy_doc("open_sorry", "The base file was an open seed; the PR closes it."),
        (root / doc_path).read_text(encoding="utf-8"),
    )

    class FakeDocker:
        network_enforced = True

        def available(self) -> bool:
            return True

        def kernel_type_signature(self, repo_root, relative, source, name, *, meta_lib_dir=None, timeout=None):
            return {"k": "const", "n": "True"}

        def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
            return _sandbox_module().CompileResult(
                ok=True,
                exit_code=0,
                stdout="",
                stderr="",
                duration_s=0.01,
                diagnostics=[],
                backend="fake-docker",
                network_enforced=True,
            )

    import rosettalean_meta.driver as meta_driver

    def no_meta():
        raise meta_driver.LeanMetaUnavailable("lake is not installed")

    monkeypatch.setattr(meta_driver, "ensure_lean_meta", no_meta)
    report = run_admission(
        root,
        manifest_path=root / "rosettalean.toml",
        diff_text=diff_text,
        base_rev=base,
        changed_files=[lean_path, doc_path],
        strict=True,
        compiler=FakeDocker(),
        require_kernel_types=True,
    )
    assert report.ok is True, report.render()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert kernel.details["kernel_types"] == "checked"
    preflight = report.stage("preflight")
    assert preflight is not None
    assert not any(v.rule == "sorry" for v in preflight.violations)


# --------------------------------------------------------------------------- #
# Cross-module local project imports inside DockerSandbox entrypoint
# --------------------------------------------------------------------------- #
def test_entrypoint_discovers_transitive_local_imports_and_ignores_comments(tmp_path) -> None:
    entrypoint = _entrypoint_module()
    workdir = tmp_path / "repo"
    (workdir / "theorems" / "seed").mkdir(parents=True)
    (workdir / "lakefile.toml").write_text('name = "opm"\n', encoding="utf-8")
    (workdir / "theorems" / "seed" / "base.lean").write_text(
        "import Mathlib\n/- comment\nimport theorems.seed.fake\n-/\ntheorem b : True := trivial\n",
        encoding="utf-8",
    )
    (workdir / "theorems" / "seed" / "mid.lean").write_text(
        'import theorems.seed.base -- inline comment\n'
        'def s : String := "import theorems.seed.string_fake"\n',
        encoding="utf-8",
    )
    (workdir / "theorems" / "seed" / "top.lean").write_text(
        "import RosettaLeanMeta\n"
        "public import theorems.seed.mid\n"
        "import theorems.seed.missing_external\n",
        encoding="utf-8",
    )
    ordered = entrypoint._discover_local_imports(str(workdir), ["theorems/seed/top.lean"])
    assert ordered == ["theorems.seed.base", "theorems.seed.mid"]


def test_entrypoint_prepare_packages_writable_build_copies_ro_build(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    # This test covers build copy permissions independently of package linking.
    packages = tmp_path / "deps_packages"
    build = tmp_path / "deps_build"
    (build / "lib" / "lean").mkdir(parents=True)
    olean = build / "lib" / "lean" / "Foo.olean"
    olean.write_bytes(b"olean-bytes")
    olean.chmod(0o444)

    monkeypatch.setattr(entrypoint, "PACKAGES_DIR", str(packages))
    monkeypatch.setattr(entrypoint, "BUILD_DIR", str(build))

    workdir = tmp_path / "work"
    workdir.mkdir()
    entrypoint._prepare_packages(str(workdir), need_writable_build=True)
    copied = workdir / ".lake" / "build" / "lib" / "lean" / "Foo.olean"
    assert copied.is_file() and not copied.is_symlink()
    assert copied.read_bytes() == b"olean-bytes"
    # Writable by the owner even though source was 0444.
    copied.write_bytes(b"rebuilt")
    assert olean.read_bytes() == b"olean-bytes"


def test_entrypoint_find_symlink_rejects_lake_build_symlink(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    root = tmp_path / "src"
    (root / ".lake" / "packages").mkdir(parents=True)
    (root / ".lake" / "build").mkdir(parents=True)
    build_path = str(root / ".lake" / "build").replace("\\", "/")

    monkeypatch.setattr(entrypoint.os.path, "islink", lambda p: str(Path(p)).replace("\\", "/") == build_path)
    assert entrypoint._find_symlink(str(root)) == ".lake/build"


def test_entrypoint_builds_local_imports_before_compile_and_extract(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    src = tmp_path / "src"
    (src / "theorems" / "seed").mkdir(parents=True)
    (src / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
    (src / "lakefile.toml").write_text('name = "opm"\n', encoding="utf-8")
    (src / "theorems" / "seed" / "helper.lean").write_text("theorem h : True := trivial\n", encoding="utf-8")
    (src / "theorems" / "seed" / "target.lean").write_text(
        "import theorems.seed.helper\ntheorem t : True := h\n", encoding="utf-8"
    )
    (src / "_probe.lean").write_text(
        "import RosettaLeanMeta\nimport theorems.seed.helper\ntheorem t : True := h\n",
        encoding="utf-8",
    )

    work_root = tmp_path / "work"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(entrypoint, "SRC_DIR", str(src))
    monkeypatch.setattr(entrypoint, "WORKDIR", str(work_root / "repo"))
    monkeypatch.setattr(entrypoint, "OUT_DIR", str(out_dir))
    monkeypatch.setattr(entrypoint, "PACKAGES_DIR", str(tmp_path / "no_pkgs"))
    monkeypatch.setattr(entrypoint, "BUILD_DIR", str(tmp_path / "no_build"))
    monkeypatch.setattr(entrypoint, "_installed_version", lambda: "4.36.0")
    monkeypatch.setattr(entrypoint, "_toolchain_bin_dir", lambda: None)

    calls: list[list[str]] = []

    def fake_run_lake(workdir, argv, env, timeout):
        calls.append(list(argv))
        if "-o" in argv:
            return {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.01}
        if "RosettaLeanAxiomCheck" in argv[-1]:
            return {"exit_code": 0, "stdout": "'t' does not depend on any axioms\n", "stderr": "", "duration_s": 0.01}
        (out_dir / "dag_1.json").write_text("{}", encoding="utf-8")
        return {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.01}

    monkeypatch.setattr(entrypoint, "_run_lake", fake_run_lake)

    # 1. Compile local dependencies directly, keeping the package cache read-only.
    monkeypatch.setenv("ROSETTALEAN_MODE", "compile")
    monkeypatch.setenv("ROSETTALEAN_AXIOM_TARGETS", json.dumps({"theorems/seed/target.lean": ["t"]}))
    assert entrypoint.main(["entrypoint", "theorems/seed/target.lean"]) == 0
    assert calls[0][:4] == ["lake", "env", "lean", "-R"]
    assert Path(calls[0][-1]).relative_to(work_root / "repo").as_posix() == "theorems/seed/helper.lean"
    assert Path(calls[0][-2]).relative_to(work_root / "repo").as_posix() == ".lake/build/lib/lean/theorems/seed/helper.olean"
    assert calls[1] == ["lake", "env", "lean", "theorems/seed/target.lean"]
    assert calls[2][:3] == ["lake", "env", "lean"] and "RosettaLeanAxiomCheck" in calls[2][3]

    # 2. Extract mode also builds `theorems.seed.helper` before running the probe.
    calls.clear()
    monkeypatch.setenv("ROSETTALEAN_MODE", "extract")
    monkeypatch.setenv("ROSETTALEAN_PROBES", json.dumps(["_probe.lean"]))
    monkeypatch.delenv("ROSETTALEAN_AXIOM_TARGETS", raising=False)
    assert entrypoint.main(["entrypoint"]) == 0
    assert calls[0][:4] == ["lake", "env", "lean", "-R"]
    assert Path(calls[0][-1]).relative_to(work_root / "repo").as_posix() == "theorems/seed/helper.lean"
    assert Path(calls[0][-2]).relative_to(work_root / "repo").as_posix() == ".lake/build/lib/lean/theorems/seed/helper.olean"
    assert calls[1] == ["lake", "env", "lean", "_probe.lean"]

    # 3. Compile mode fails closed if an imported module emits a sorry warning.
    def fake_run_lake_sorry(workdir, argv, env, timeout):
        if "-o" in argv:
            return {
                "exit_code": 0,
                "stdout": "warning: theorems/seed/helper.lean:1:0: declaration uses `sorry`\n",
                "stderr": "",
                "duration_s": 0.01,
            }
        return {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.01}

    monkeypatch.setattr(entrypoint, "_run_lake", fake_run_lake_sorry)
    monkeypatch.setenv("ROSETTALEAN_MODE", "compile")
    monkeypatch.setenv("ROSETTALEAN_AXIOM_TARGETS", json.dumps({"theorems/seed/target.lean": ["t"]}))
    assert entrypoint.main(["entrypoint", "theorems/seed/target.lean"]) == 1


# --------------------------------------------------------------------------- #
# Same-backend lean-meta-docker base DAG extraction & symlink safety
# --------------------------------------------------------------------------- #
def test_base_dag_for_rsi_uses_docker_extractor_and_passes_deps_root(tmp_path, monkeypatch) -> None:
    import rosettalean_meta.driver as meta_driver
    from rosettalean_verifier.manifest import Manifest
    from helpers import commit_all, init_git_repo, manifest_text, write_repo

    lean_path = "theorems/seed_inequalities/cauchy_schwarz.lean"
    doc_path = "theorems/seed_inequalities/cauchy_schwarz.md"
    base_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℝ) : True := by\n"
        "  have h1 : True := trivial\n"
        "  exact h1\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    head_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℝ) : True := trivial\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    repo = write_repo(
        tmp_path / "repo",
        {
            lean_path: base_lean,
            doc_path: _cauchy_doc("verified"),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(cross_branch=True),
    )
    (repo / ".lake" / "packages").mkdir(parents=True)
    (repo / ".lake" / "build").mkdir(parents=True)
    init_git_repo(repo)
    base = commit_all(repo, "verified base")
    (repo / lean_path).write_text(head_lean, encoding="utf-8")
    commit_all(repo, "head refactor")

    seen: dict[str, object] = {}

    class FakeSandbox:
        network_enforced = True

        def available(self) -> bool:
            return True

        def extract_dag_tree(
            self,
            repo_root,
            relative,
            source_text,
            lean_name,
            local_names,
            *,
            meta_lib_dir=None,
            timeout=None,
            deps_root=None,
        ):
            stage = Path(repo_root)
            seen["repo_root"] = stage
            seen["deps_root"] = deps_root
            seen["source_text"] = source_text
            seen["has_toolchain"] = (stage / "lean-toolchain").is_file()
            seen["has_lakefile"] = (stage / "lakefile.toml").is_file()
            seen["has_symlinks"] = any(p.is_symlink() for p in stage.rglob("*"))
            raw_dag = {
                "schema_version": "1.0",
                "target": {"name": lean_name, "kind": "theorem", "source_file": relative, "statement": ""},
                "generator": {"backend": "lean-meta", "version": "0.1.0", "toolchain": ""},
                "generated_at": "2026-01-01T00:00:00Z",
                "nodes": [
                    {
                        "id": lean_name,
                        "short": "cauchy_schwarz_two",
                        "kind": "theorem",
                        "layer": "project",
                        "declared_in_repo": True,
                        "expr_size": 120,
                        "statement_size": 20,
                        "proof_size": 100,
                        "depth": 0,
                        "fanout": 0,
                        "is_root": True,
                        "depends_on": [],
                    }
                ],
                "edges": [],
                "roots": [lean_name],
                "sbom": {"infrastructure": [], "project": [lean_name]},
                "metrics": {"node_count": 1, "edge_count": 0, "infrastructure_count": 0, "project_count": 1, "max_depth": 0},
            }
            return raw_dag, None

    monkeypatch.setattr(meta_driver, "ensure_lean_meta", lambda *a, **kw: None)
    common_mod = _action_script("common")
    attribution = _action_script("attribution")
    monkeypatch.setattr(common_mod, "ROOT", repo.resolve())
    monkeypatch.setattr(attribution, "ROOT", repo.resolve())
    monkeypatch.setenv("BASE_SHA", base)

    manifest = Manifest.load(repo / "rosettalean.toml")
    head_report = {
        "backend": "lean-meta-docker",
        "modules": [
            {
                "file": lean_path,
                "root": "OpenPolymath.SeedInequalities.cauchy_schwarz_two",
                "backend": "lean-meta-docker",
            }
        ],
        "warnings": [],
    }
    base_status, base_dag = attribution._base_dag_for_rsi(
        manifest,
        base,
        [lean_path],
        head_report,
        backend="auto",
        sandbox=FakeSandbox(),
    )
    assert base_status == "verified"
    assert base_dag is not None
    assert base_dag["generator"]["backend"] == "lean-meta-docker"
    assert seen["repo_root"] != repo.resolve()
    assert seen["deps_root"] == repo.resolve()
    assert "have h1 : True := trivial" in str(seen["source_text"])
    assert seen["has_toolchain"] is True
    assert seen["has_lakefile"] is True
    assert seen["has_symlinks"] is False

    # Fail closed against incompatible scales: if sandbox fails under backend="auto",
    # _base_dag_for_rsi never returns a source-heuristic base DAG for a lean-meta-docker head.
    class FailingSandbox(FakeSandbox):
        def extract_dag_tree(self, *args, **kwargs):
            raise _sandbox_module().SandboxError("docker probe failed")

    warn_report = {
        "backend": "lean-meta-docker",
        "modules": list(head_report["modules"]),
        "warnings": [],
    }
    status2, dag2 = attribution._base_dag_for_rsi(
        manifest,
        base,
        [lean_path],
        warn_report,
        backend="auto",
        sandbox=FailingSandbox(),
    )
    assert status2 == "verified"
    assert dag2 is None
    assert any("does not match head backend" in w or "failed" in w for w in warn_report["warnings"])

    # When head itself used source-heuristic, base uses extract_dag_from_source.
    source_head_report = {
        "backend": "source-heuristic",
        "modules": [
            {
                "file": lean_path,
                "root": "OpenPolymath.SeedInequalities.cauchy_schwarz_two",
                "backend": "source-heuristic",
            }
        ],
        "warnings": [],
    }
    status3, dag3 = attribution._base_dag_for_rsi(
        manifest,
        base,
        [lean_path],
        source_head_report,
        backend="auto",
        sandbox=FakeSandbox(),
    )
    assert status3 == "verified"
    assert dag3 is not None
    assert dag3["generator"]["backend"] == "source-heuristic"


def test_base_dag_for_rsi_rejects_symlink_in_base_tree(tmp_path, monkeypatch) -> None:
    import subprocess
    from rosettalean_verifier.manifest import Manifest
    from helpers import commit_all, init_git_repo, manifest_text, run_git, write_repo

    lean_path = "theorems/seed_inequalities/cauchy_schwarz.lean"
    doc_path = "theorems/seed_inequalities/cauchy_schwarz.md"
    base_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem cauchy_schwarz_two (a b c d : ℝ) : True := trivial\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    repo = write_repo(
        tmp_path / "repo",
        {
            lean_path: base_lean,
            doc_path: _cauchy_doc("verified"),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    run_git(repo, ["add", "-A"])
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(repo),
        input="/etc/passwd",
        capture_output=True,
        text=True,
        check=True,
    )
    run_git(repo, ["update-index", "--add", "--cacheinfo", f"120000,{blob.stdout.strip()},theorems/evil_link.lean"])
    run_git(repo, ["commit", "-q", "-m", "base with symlink in tree"])
    base = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()

    common_mod = _action_script("common")
    attribution = _action_script("attribution")
    monkeypatch.setattr(common_mod, "ROOT", repo.resolve())
    monkeypatch.setattr(attribution, "ROOT", repo.resolve())
    monkeypatch.setenv("BASE_SHA", base)

    manifest = Manifest.load(repo / "rosettalean.toml")
    report = {
        "backend": "source-heuristic",
        "modules": [{"file": lean_path, "root": "OpenPolymath.SeedInequalities.cauchy_schwarz_two"}],
        "warnings": [],
    }
    status, dag = attribution._base_dag_for_rsi(manifest, base, [lean_path], report)
    assert status == "verified"
    assert dag is None
    assert any("symbolic link" in w for w in report["warnings"])


def test_entrypoint_links_package_cache(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    packages = tmp_path / "packages"
    packages.mkdir()
    monkeypatch.setattr(entrypoint, "PACKAGES_DIR", str(packages))
    monkeypatch.setattr(entrypoint, "BUILD_DIR", str(tmp_path / "absent"))
    work = tmp_path / "work"
    try:
        entrypoint._prepare_packages(str(work), need_writable_build=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            import pytest
            pytest.skip("Windows account lacks symlink privilege; exercised on Linux")
        raise
    link = work / ".lake" / "packages"
    assert link.is_symlink() and link.samefile(packages)
