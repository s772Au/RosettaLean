"""Providers, retrieval alignment, the formalisation repair loop and narratives."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from rosettalean_translator.formalize import (
    CandidateCheck,
    CompileOutcome,
    FormalizationRequest,
    Formalizer,
    ScriptedCompiler,
    extract_lean_code,
)
from rosettalean_translator.informalize import (
    InformalizationRequest,
    Informalizer,
    NarrativeError,
    count_tactic_lines,
    lean_to_latex,
    strip_code,
    validate_narrative,
)
from rosettalean_translator.pipeline import TranslationPipeline
from rosettalean_translator.providers import (
    Completion,
    HttpResult,
    MockProvider,
    OpenAICompatibleProvider,
    ProviderError,
    ProviderRouter,
    RouteConfig,
    RouterConfig,
)
from rosettalean_translator.rag import (
    AlignmentResult,
    CorpusEntry,
    MathlibIndex,
    ScoredEntry,
    build_corpus_from_lean_files,
)
from rosettalean_translator.trajectory import TrajectoryWriter, read_trajectory, summarize_trajectory

from helpers import LEAN_MODULE_PROVED

BT = chr(96)
FENCE = BT * 3

CONTEXT = """import Mathlib.Data.Nat.Prime.Infinite

namespace OpenPolymath.NumberTheory

theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  sorry

end OpenPolymath.NumberTheory
"""

GOOD_SOURCE = LEAN_MODULE_PROVED
BAD_SOURCE = CONTEXT

PLAN = "Plan: instantiate Nat.exists_infinite_primes at n and extract the witness."

CORPUS = [
    CorpusEntry(name="Nat.Prime", kind="def", signature="Nat -> Prop", module="Mathlib.Data.Nat.Prime.Basic",
                doc="prime numbers"),
    CorpusEntry(name="Nat.exists_infinite_primes", kind="theorem",
                signature="forall n : Nat, exists p, n < p and p.Prime",
                module="Mathlib.Data.Nat.Prime.Infinite", doc="infinitely many primes, Euclid"),
    CorpusEntry(name="Nat.prime_def_lt", kind="theorem", signature="n < p -> p.Prime -> ...",
                module="Mathlib.Data.Nat.Prime.Basic"),
]


def fenced(source: str) -> str:
    return "Here is the complete file.\n\n" + FENCE + "lean\n" + source + "\n" + FENCE + "\n"


def request() -> FormalizationRequest:
    return FormalizationRequest(
        theorem_id="openpolymath.number_theory.exists_prime_gt",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        nl_statement="For every natural number n there is a prime p with n < p.",
        lean_file="theorems/number_theory/primes.lean",
        context_source=CONTEXT,
        source_ref="Euclid IX.20",
    )


def make_router(reasoning_script, execution_script) -> ProviderRouter:
    return ProviderRouter(MockProvider(list(reasoning_script)), MockProvider(list(execution_script)))


# -- providers ------------------------------------------------------------
def test_openai_provider_parses_content_and_reasoning() -> None:
    payload = {
        "model": "test-model",
        "choices": [
            {"message": {"content": "hello", "reasoning_content": "because reasons"}, "finish_reason": "stop"}
        ],
        "usage": {"total_tokens": 7},
    }

    def transport(url, headers, body, timeout):
        assert headers["Authorization"] == "Bearer secret"
        parsed = json.loads(body)
        assert parsed["model"] == "test-model"
        return HttpResult(200, json.dumps(payload))

    provider = OpenAICompatibleProvider(
        RouteConfig(base_url="https://example.test/v1", model="test-model", api_key="secret"),
        transport=transport,
    )
    completion = provider.complete([{"role": "user", "content": "hi"}])
    assert completion.text == "hello"
    assert completion.reasoning == "because reasons"
    assert completion.usage["total_tokens"] == 7


def test_openai_provider_retries_transient_errors() -> None:
    attempts = {"count": 0}

    def transport(url, headers, body, timeout):
        attempts["count"] += 1
        if attempts["count"] < 3:
            return HttpResult(503, "unavailable")
        return HttpResult(200, json.dumps({"choices": [{"message": {"content": "ok"}}]}))

    sleeps: list[float] = []
    provider = OpenAICompatibleProvider(
        RouteConfig(base_url="https://example.test/v1", model="m"),
        transport=transport,
        retries=3,
        backoff_seconds=0.01,
        sleep=sleeps.append,
    )
    completion = provider.complete([{"role": "user", "content": "hi"}])
    assert completion.text == "ok"
    assert attempts["count"] == 3
    assert len(sleeps) == 2


def test_openai_provider_does_not_retry_client_errors() -> None:
    def transport(url, headers, body, timeout):
        return HttpResult(400, '{"error": {"message": "bad request"}}')

    provider = OpenAICompatibleProvider(RouteConfig(base_url="https://example.test/v1", model="m"), transport=transport)
    with pytest.raises(ProviderError, match="400"):
        provider.complete([{"role": "user", "content": "hi"}])


def test_openai_provider_raises_on_malformed_json() -> None:
    def transport(url, headers, body, timeout):
        return HttpResult(200, "not json")

    provider = OpenAICompatibleProvider(RouteConfig(base_url="https://example.test/v1", model="m"), transport=transport)
    with pytest.raises(ProviderError, match="non-JSON"):
        provider.complete([{"role": "user", "content": "hi"}])


def test_provider_redaction_never_leaks_keys() -> None:
    config = RouterConfig(base_url="https://example.test/v1", reasoning_model="r", execution_model="e", api_key="top-secret")
    redacted = config.redacted()
    assert "top-secret" not in json.dumps(redacted)
    assert redacted["reasoning"]["api_key"] == "***"


def test_router_dispatches_routes() -> None:
    reasoning = MockProvider(["plan"])
    execution = MockProvider([fenced(GOOD_SOURCE)])
    router = ProviderRouter(reasoning, execution)
    assert router.complete("reasoning", [{"role": "user", "content": "x"}]).text == "plan"
    assert "theorem" in router.complete("execution", [{"role": "user", "content": "y"}]).text
    assert len(reasoning.calls) == 1
    assert len(execution.calls) == 1
    with pytest.raises(ProviderError, match="unknown route"):
        router.complete("repair", [{"role": "user", "content": "z"}])


def test_router_models_from_config() -> None:
    router = ProviderRouter.from_config(
        RouterConfig(base_url="https://example.test/v1", reasoning_model="deep", execution_model="fast"),
        transport=lambda *args: HttpResult(500, {}, ""),
    )
    assert router.models() == {"reasoning": "deep", "execution": "fast"}


# -- retrieval ------------------------------------------------------------
def test_index_ranks_named_concept_first() -> None:
    index = MathlibIndex(CORPUS)
    results = index.search("does Nat.exists_infinite_primes hold for every n")
    assert results
    assert results[0].entry.name == "Nat.exists_infinite_primes", [entry.entry.name for entry in results]


def test_index_surfaces_concept_for_prose_query() -> None:
    index = MathlibIndex(CORPUS)
    results = index.search("infinitely many primes greater than n")
    names = [entry.entry.name for entry in results]
    assert "Nat.exists_infinite_primes" in names
    assert "Nat.Prime" in names


def test_alignment_flags_new_definitions() -> None:
    index = MathlibIndex(CORPUS)
    result = index.align(
        "For every epsilon there is a prime gap of a given size, using the new notion of admissible tuple",
        proposed_names=["OpenPolymath.admissibleTuple"],
    )
    assert "OpenPolymath.admissibleTuple" in result.new_definitions
    rendered = result.render_prompt_block()
    assert "NEW DEFINITION PROPOSALS" in rendered


def test_alignment_reuse_block_mentions_mathlib_names() -> None:
    index = MathlibIndex(CORPUS)
    result = index.align("infinitely many primes")
    assert any(entry.entry.name == "Nat.exists_infinite_primes" for entry in result.reuse)
    block = result.render_prompt_block()
    assert "EXISTING DECLARATIONS" in block
    assert "Nat.exists_infinite_primes" in block


def test_alignment_with_repository_index() -> None:
    repo_index = MathlibIndex(
        [CorpusEntry(name="OpenPolymath.NumberTheory.exists_prime_gt", kind="theorem", module="local")]
    )
    main_index = MathlibIndex(CORPUS)
    result = main_index.align("exists prime gt for a bounded n", repo_index=repo_index)
    sources = {entry.source for entry in result.candidates}
    assert "repository" in sources


def test_corpus_built_from_lean_files(tmp_path) -> None:
    source = tmp_path / "theorems" / "x" / "y.lean"
    source.parent.mkdir(parents=True)
    source.write_text(GOOD_SOURCE, encoding="utf-8")
    entries = build_corpus_from_lean_files([source], root=tmp_path)
    assert entries
    assert entries[0].name == "OpenPolymath.NumberTheory.exists_prime_gt"


# -- formalisation --------------------------------------------------------
def test_extract_lean_code_prefers_longest_fence() -> None:
    text = "Example: " + FENCE + "lean\ntheorem tiny : True := trivial\n" + FENCE + "\n" + fenced(GOOD_SOURCE)
    extracted = extract_lean_code(text)
    assert extracted is not None
    assert "Nat.exists_infinite_primes" in extracted


def test_extract_lean_code_handles_unfenced_answer() -> None:
    assert extract_lean_code("import Mathlib\n\ntheorem x : True := trivial\n") is not None
    assert extract_lean_code("no code here at all") is None


def test_formalizer_prompt_contains_mandatory_alignment(tmp_path) -> None:
    router = make_router([PLAN], [fenced(GOOD_SOURCE)])
    index = MathlibIndex(CORPUS)
    formalizer = Formalizer(router, index, compiler=ScriptedCompiler([None]), trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "t1.jsonl")
    plan_call, generate_call = router.reasoning.calls[0], router.execution.calls[0]
    plan_prompt = plan_call["messages"][-1]["content"]
    assert "EXISTING DECLARATIONS" in plan_prompt
    assert "Nat.exists_infinite_primes" in plan_prompt
    generate_prompt = generate_call["messages"][-1]["content"]
    assert "EXISTING DECLARATIONS" in generate_prompt
    assert "PROOF PLAN" in generate_prompt
    assert result.ok
    assert result.verified


def test_formalizer_repair_loop_recovers_from_placeholder(tmp_path) -> None:
    router = make_router([PLAN, "Use Nat.exists_infinite_primes."], [fenced(BAD_SOURCE), fenced(GOOD_SOURCE)])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([None]), trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "repair.jsonl")
    assert result.ok and result.verified
    assert result.attempts == 2
    assert result.checks[0].preflight.ok is False
    assert result.checks[1].preflight.ok is True
    # the hostile candidate was never compiled: preflight must gate the compiler
    assert result.checks[0].compile_outcome.skipped is True


def test_formalizer_rejects_tampered_statement(tmp_path) -> None:
    tampered = GOOD_SOURCE.replace("∃ p, n < p ∧ p.Prime", "∃ p, n ≤ p ∧ p.Prime")
    router = make_router([PLAN, "diagnosis"], [fenced(tampered), fenced(tampered)])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([None, None]), trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "tampered.jsonl")
    assert not result.ok
    assert any(check.signature_ok is False for check in result.checks)


def test_formalizer_without_compiler_warns(tmp_path) -> None:
    router = make_router([PLAN], [fenced(GOOD_SOURCE)])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=None, trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "no-compiler.jsonl")
    assert result.ok
    assert result.verified is False
    assert result.warning and "kernel check skipped" in result.warning


def test_formalizer_kernel_failure_is_reported(tmp_path) -> None:
    failure = CompileOutcome(
        ok=False,
        backend="scripted",
        diagnostics=[{"file": "x.lean", "line": 4, "column": 3, "severity": "error", "message": "unknown identifier"}],
    )
    router = make_router([PLAN, "diagnosis"], [fenced(GOOD_SOURCE), fenced(GOOD_SOURCE)])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([failure, None]), trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "kernel-fail.jsonl")
    assert result.ok
    assert result.checks[0].compile_outcome.ok is False
    assert result.checks[1].compile_outcome.ok is True


def test_trajectory_is_valid_and_hashed(tmp_path) -> None:
    router = make_router([PLAN], [fenced(GOOD_SOURCE)])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([None]), trajectory_dir=tmp_path)
    path = tmp_path / "schema.jsonl"
    result = formalizer.run(request(), trajectory_path=path)
    header, events = read_trajectory(path)
    assert header.id == request().theorem_id
    names = [event["event"] for event in events]
    for expected in ("retrieval", "alignment", "prompt", "completion", "preflight", "compile", "verdict"):
        assert expected in names, names
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    assert result.trajectory_hash == digest
    summary = summarize_trajectory(path)
    assert summary.id == request().theorem_id
    assert summary.to_dict()["sha256"] == digest


def test_formalizer_records_error_on_exhausted_provider(tmp_path) -> None:
    router = make_router([], [])
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([None]), trajectory_dir=tmp_path)
    result = formalizer.run(request(), trajectory_path=tmp_path / "exhausted.jsonl")
    assert not result.ok
    assert "ProviderError" in (result.error or "")
    _, events = read_trajectory(tmp_path / "exhausted.jsonl")
    assert events[-1]["event"] == "error"


# -- informalisation ------------------------------------------------------
def dag_fixture(repo_root) -> dict:
    return json.loads(
        (repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json").read_text(encoding="utf-8")
    )


TREE = {
    "tree": {
        "id": "g0",
        "goal": "∀ n : Nat, ∃ p, n < p ∧ p.Prime",
        "tactic": "intro n",
        "children": [
            {"id": "g1", "goal": "∃ p, n < p ∧ p.Prime", "tactic": "apply exists_prime_gt", "children": []}
        ],
    }
}


def test_informalizer_uses_dag_and_tree(repo_root) -> None:
    source = (repo_root / "spec" / "examples" / "theorems" / "number_theory" / "infinitude_of_primes.lean").read_text(encoding="utf-8")
    informalizer = Informalizer()
    result = informalizer.render(
        InformalizationRequest(
            theorem_id="openpolymath.number_theory.infinitude_of_primes",
            lean_name="OpenPolymath.NumberTheory.infinitude_of_primes",
            lean_source=source,
            nl_statement="For every natural number n there exists a prime p greater than n.",
            dag=dag_fixture(repo_root),
            proof_tree=TREE,
            contributors=[{"name": "Ada Lovelace", "score": 12.4}],
            joint_attribution="The OpenPolymath Collaboration",
            trajectory_hash="sha256:" + "a" * 64,
        )
    )
    assert result.used_dag and result.used_proof_tree
    sections = [line[3:].strip() for line in result.markdown.splitlines() if line.startswith("## ")]
    assert "Proof state tree" in sections
    assert "Key lemmas and their role" in sections
    assert "Infrastructure dependencies (SBOM)" in sections
    assert "theorem" not in result.markdown.lower().split("## proof state tree")[0].split("## informal statement")[1][:20]
    assert "Ada Lovelace" in result.markdown


def test_informalizer_guard_rejects_tactic_dump() -> None:
    dump = "\n".join(
        ["## Proof idea", "", "intro n", "simp [Nat.exists_infinite_primes]", "exact ⟨p, hpn, hp⟩", "rw [h]"]
    )
    assert count_tactic_lines(dump) >= 3
    with pytest.raises(NarrativeError):
        validate_narrative(dump)


def test_informalizer_guard_allows_prose_and_code_fences() -> None:
    narrative = (
        "## Informal statement\n\nThe primes are infinite.\n\n"
        "## Proof idea\n\nThe argument is Euclid's factorial witness.\n"
    )
    validate_narrative(narrative)
    assert strip_code(FENCE + "lean\nintro n\n" + FENCE).strip() == ""


def test_latex_rendering_of_lean_symbols() -> None:
    rendered = lean_to_latex("∀ n : ℕ, n < p ∧ p.Prime")
    assert "\\forall" in rendered
    assert "\\mathbb{N}" in rendered
    assert "\\land" in rendered


def test_informalizer_enrichment_uses_reasoner(repo_root) -> None:
    provider = MockProvider(["The key idea is to take a prime divisor of a factorial witness."])
    router = ProviderRouter(provider)
    source = (repo_root / "spec" / "examples" / "theorems" / "number_theory" / "infinitude_of_primes.lean").read_text(encoding="utf-8")
    result = Informalizer(router, enrich=True).render(
        InformalizationRequest(
            theorem_id="openpolymath.number_theory.infinitude_of_primes",
            lean_name="OpenPolymath.NumberTheory.infinitude_of_primes",
            lean_source=source,
            dag=dag_fixture(repo_root),
            proof_tree=TREE,
        )
    )
    assert result.provider_used
    assert "factorial witness" in result.markdown


def test_informalizer_enrichment_failure_falls_back(repo_root) -> None:
    provider = MockProvider(["intro n\nsimp\nexact h\nrw [h]\ncase inl => simp"])
    router = ProviderRouter(provider)
    source = (repo_root / "spec" / "examples" / "theorems" / "number_theory" / "infinitude_of_primes.lean").read_text(encoding="utf-8")
    result = Informalizer(router, enrich=True).render(
        InformalizationRequest(
            theorem_id="openpolymath.number_theory.infinitude_of_primes",
            lean_name="OpenPolymath.NumberTheory.infinitude_of_primes",
            lean_source=source,
            dag=dag_fixture(repo_root),
        )
    )
    assert result.provider_used is False
    assert result.warning and "guard" in result.warning


# -- pipeline -------------------------------------------------------------
def test_pipeline_builds_a_paired_document(repo_root, tmp_path) -> None:
    router = make_router([PLAN], [fenced(GOOD_SOURCE)])
    pipeline = TranslationPipeline(router, MathlibIndex(CORPUS))
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=ScriptedCompiler([None]))
    result = formalizer.run(request())
    narrative = pipeline.informalize(
        InformalizationRequest(
            theorem_id=request().theorem_id,
            lean_name=request().lean_name,
            lean_source=GOOD_SOURCE,
            nl_statement=request().nl_statement,
            dag=dag_fixture(repo_root),
            proof_tree=TREE,
            contributors=[{"name": "Ada Lovelace", "score": 10.0}],
            joint_attribution="The OpenPolymath Collaboration",
        )
    )
    document = pipeline.build_pair(
        theorem_id=request().theorem_id,
        lean_file=request().lean_file,
        source_ref="Euclid",
        dag=dag_fixture(repo_root),
        narrative=narrative,
        contributors=[{"name": "Ada Lovelace", "score": 10.0}],
        joint_attribution="The OpenPolymath Collaboration",
        formalization=result,
    )
    rendered = document.render()
    assert "status: verified" in rendered
    assert "trajectory_hash: " + result.trajectory_hash in rendered
    assert "Nat.exists_infinite_primes" in rendered


def test_pipeline_refuses_verified_without_kernel_check() -> None:
    router = make_router([PLAN], [fenced(GOOD_SOURCE)])
    pipeline = TranslationPipeline(router, MathlibIndex(CORPUS))
    formalizer = Formalizer(router, MathlibIndex(CORPUS), compiler=None)
    result = formalizer.run(request())
    narrative = Informalizer().render(
        InformalizationRequest(
            theorem_id=request().theorem_id,
            lean_name=request().lean_name,
            lean_source=GOOD_SOURCE,
            dag=None,
        )
    )
    with pytest.raises(ValueError, match="kernel-checked"):
        pipeline.build_pair(
            theorem_id=request().theorem_id,
            lean_file=request().lean_file,
            source_ref="Euclid",
            dag={"nodes": [], "roots": [], "sbom": {"project": [], "infrastructure": []}},
            narrative=narrative,
            contributors=[{"name": "Ada", "score": 1.0}],
            joint_attribution="J",
            formalization=result,
            status="verified",
        )


def test_repo_index_loading(tmp_path) -> None:
    src = tmp_path / "theorems" / "d" / "m.lean"
    src.parent.mkdir(parents=True)
    src.write_text(GOOD_SOURCE, encoding="utf-8")
    index = TranslationPipeline.load_repository_index(
        TranslationPipeline(make_router([PLAN], [fenced(GOOD_SOURCE)]), MathlibIndex([])),
        tmp_path,
    )
    assert any(entry.entry.name.startswith("OpenPolymath") for entry in index.search("prime greater than"))


def test_loopback_transport_bypasses_system_proxy(monkeypatch) -> None:
    import http.server
    import json
    import threading

    from rosettalean_translator.providers import urllib_transport

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # noqa: A002 - silence access logs
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    try:
        result = urllib_transport(
            f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions",
            {"Content-Type": "application/json"},
            b"{}",
            5.0,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.status == 200
    assert "ok" in result.text


def test_non_loopback_transport_still_allows_normal_urls(monkeypatch) -> None:
    from rosettalean_translator.providers import is_loopback_url

    assert is_loopback_url("http://localhost:11434/v1/models")
    assert is_loopback_url("http://127.0.0.1:8080/v1")
    assert is_loopback_url("http://[::1]:8080/v1")
    assert not is_loopback_url("https://api.deepseek.com/v1")
