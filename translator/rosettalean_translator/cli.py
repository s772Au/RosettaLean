"""`rosettalean-translate` command line interface.

Provider configuration is read from flags first, environment second:

    ROSETTALEAN_BASE_URL          e.g. https://api.openai.com/v1 or http://localhost:11434/v1
    ROSETTALEAN_API_KEY           optional for local servers
    ROSETTALEAN_REASONING_MODEL   planning/repair model
    ROSETTALEAN_EXECUTION_MODEL   Lean-emitting model

No key is ever printed; diagnostics use the redacted route view.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .formalize import FormalizationRequest, Formalizer, RepoCompiler
from .informalize import InformalizationRequest, Informalizer
from .providers import ProviderRouter, RouterConfig
from .rag import MathlibIndex, build_corpus_from_lean_files, discover_lean_files
from .trajectory import summarize_trajectory


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _router_config(args) -> RouterConfig:
    base_url = args.base_url or _env("ROSETTALEAN_BASE_URL", "https://api.openai.com/v1")
    api_key = args.api_key or _env("ROSETTALEAN_API_KEY", "")
    reasoning = args.reasoning_model or _env("ROSETTALEAN_REASONING_MODEL", args.model or "")
    execution = args.execution_model or _env("ROSETTALEAN_EXECUTION_MODEL", args.model or reasoning)
    if not reasoning or not execution:
        raise SystemExit(
            "no model configured: pass --model/--reasoning-model/--execution-model "
            "or set ROSETTALEAN_REASONING_MODEL / ROSETTALEAN_EXECUTION_MODEL"
        )
    return RouterConfig(
        base_url=base_url,
        reasoning_model=reasoning,
        execution_model=execution,
        api_key=api_key,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        timeout=args.timeout,
    )


def _load_context(path: str | None) -> str:
    if not path:
        if not sys.stdin.isatty():
            return sys.stdin.read()
        raise SystemExit("provide --context FILE or pipe the context module on stdin")
    return Path(path).read_text(encoding="utf-8")


def cmd_formalize(args) -> int:
    config = _router_config(args)
    index = MathlibIndex.from_jsonl(args.index) if args.index else MathlibIndex([])
    compiler = None
    if args.repo_root:
        try:
            from rosettalean_verifier.manifest import Manifest
            from rosettalean_verifier.sandbox import select_compiler

            manifest = Manifest.load(args.config) if args.config else Manifest.find(args.repo_root)
            compiler = RepoCompiler(args.repo_root, select_compiler(manifest=manifest))
        except Exception as exc:  # noqa: BLE001 - degrade to unverified generation
            print(f"warning: no compiler backend ({exc}); generation will be unverified", file=sys.stderr)
    formalizer = Formalizer(
        ProviderRouter.from_config(config),
        index,
        compiler=compiler,
        trajectory_dir=args.trajectory_dir,
        max_repair_rounds=args.max_repair_rounds,
    )
    request = FormalizationRequest(
        theorem_id=args.theorem_id,
        lean_name=args.lean_name,
        nl_statement=args.statement,
        lean_file=args.lean_file,
        context_source=_load_context(args.context),
        source_ref=args.source_ref,
        title=args.title or "",
        proposed_names=tuple(args.propose or ()),
        extra_instructions=args.instructions or "",
    )
    result = formalizer.run(request, trajectory_path=args.trajectory)
    if args.out:
        Path(args.out).write_text(result.lean_source, encoding="utf-8")
        print(f"wrote {args.out}")
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.summary())
    if not args.json and not args.out and result.lean_source:
        print("\n--- generated Lean ---")
        print(result.lean_source)
    return 0 if result.ok else 2


def cmd_informalize(args) -> int:
    lean_source = Path(args.lean).read_text(encoding="utf-8")
    dag = json.loads(Path(args.dag).read_text(encoding="utf-8")) if args.dag else None
    tree = json.loads(Path(args.tree).read_text(encoding="utf-8")) if args.tree else None
    router = None
    if args.enrich:
        try:
            router = ProviderRouter.from_config(_router_config(args))
        except SystemExit:
            print("warning: no provider configured, rendering deterministically", file=sys.stderr)
    informalizer = Informalizer(router, enrich=args.enrich)
    request = InformalizationRequest(
        theorem_id=args.theorem_id or args.lean_name,
        lean_name=args.lean_name,
        lean_source=lean_source,
        nl_statement=args.statement or "",
        title=args.title or "",
        source_ref=args.source_ref or "",
        dag=dag,
        proof_tree=tree,
        trajectory_hash=args.trajectory_hash or "",
    )
    result = informalizer.render(request)
    if args.out:
        Path(args.out).write_text(result.markdown, encoding="utf-8")
        print(f"wrote {args.out} ({len(result.markdown)} chars)")
    else:
        print(result.markdown)
    return 0


def cmd_alignment(args) -> int:
    index = MathlibIndex.from_jsonl(args.index) if args.index else MathlibIndex([])
    result = index.align(args.statement, proposed_names=args.propose or ())
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.render_prompt_block())
    return 0


def cmd_build_index(args) -> int:
    files = discover_lean_files(args.root, subdir=args.subdir)
    entries = build_corpus_from_lean_files(files, module_prefix=args.module_prefix or "", root=args.root)
    index = MathlibIndex(entries, source="index")
    out = Path(args.out)
    index.write_jsonl(out)
    print(f"wrote {out} with {len(entries)} declaration(s) from {len(files)} file(s)")
    return 0


def cmd_trajectory(args) -> int:
    path = Path(args.path)
    if args.summary:
        summary = summarize_trajectory(path)
        print(json.dumps(summary.to_dict(), indent=2))
        return 0
    from .trajectory import read_trajectory

    header, events = read_trajectory(path)
    print(f"trajectory {header.id}: {len(events)} event(s)")
    for event in events:
        print(f"  [{event['seq']:>3}] {event['event']}")
    return 0


def cmd_config(args) -> int:
    config = _router_config(args)
    print(json.dumps(config.redacted(), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rosettalean-translate", description="RosettaLean NL <-> Lean translator")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None, help="OpenAI-compatible API key (prefer ROSETTALEAN_API_KEY)")
    parser.add_argument("--model", default=None, help="single model for both routes")
    parser.add_argument("--reasoning-model", default=None)
    parser.add_argument("--execution-model", default=None)
    parser.add_argument("--temperature", type=float, default=0.2)
    parser.add_argument("--max-tokens", type=int, default=8192)
    parser.add_argument("--timeout", type=float, default=180.0)
    sub = parser.add_subparsers(dest="command", required=True)

    formalize = sub.add_parser("formalize", help="NL -> Lean with retrieval alignment and repair loop")
    formalize.add_argument("--theorem-id", required=True)
    formalize.add_argument("--lean-name", required=True)
    formalize.add_argument("--statement", required=True, help="natural-language statement")
    formalize.add_argument("--lean-file", required=True, help="repository-relative target .lean path")
    formalize.add_argument("--context", default=None, help="existing module with the placeholder proof")
    formalize.add_argument("--index", default=None, help="Mathlib retrieval corpus (JSONL)")
    formalize.add_argument("--repo-root", default=None, help="checkout to compile candidates in")
    formalize.add_argument("--config", default=None, help="rosettalean.toml for the checkout")
    formalize.add_argument("--source-ref", default="")
    formalize.add_argument("--title", default="")
    formalize.add_argument("--propose", action="append", help="candidate new declaration name")
    formalize.add_argument("--instructions", default="")
    formalize.add_argument("--trajectory", default=None)
    formalize.add_argument("--trajectory-dir", default=None)
    formalize.add_argument("--max-repair-rounds", type=int, default=3)
    formalize.add_argument("--out", default=None, help="write the generated Lean file")
    formalize.add_argument("--json", action="store_true")

    informalize = sub.add_parser("informalize", help="Proof DAG + proof tree -> structured Markdown")
    informalize.add_argument("--lean", required=True)
    informalize.add_argument("--lean-name", required=True)
    informalize.add_argument("--theorem-id", default=None)
    informalize.add_argument("--dag", default=None)
    informalize.add_argument("--tree", default=None)
    informalize.add_argument("--statement", default=None)
    informalize.add_argument("--title", default=None)
    informalize.add_argument("--source-ref", default=None)
    informalize.add_argument("--trajectory-hash", default=None)
    informalize.add_argument("--enrich", action="store_true")
    informalize.add_argument("--out", default=None)

    alignment = sub.add_parser("alignment", help="inspect the retrieval/alignment result")
    alignment.add_argument("--statement", required=True)
    alignment.add_argument("--index", default=None)
    alignment.add_argument("--propose", action="append")
    alignment.add_argument("--json", action="store_true")

    index_cmd = sub.add_parser("build-index", help="build a retrieval corpus from Lean sources")
    index_cmd.add_argument("--root", required=True)
    index_cmd.add_argument("--subdir", default=".")
    index_cmd.add_argument("--module-prefix", default=None)
    index_cmd.add_argument("--out", required=True)

    trajectory = sub.add_parser("trajectory", help="inspect a trajectory JSONL")
    trajectory.add_argument("path")
    trajectory.add_argument("--summary", action="store_true")

    config = sub.add_parser("config", help="print the redacted provider configuration")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "formalize": cmd_formalize,
        "informalize": cmd_informalize,
        "alignment": cmd_alignment,
        "build-index": cmd_build_index,
        "trajectory": cmd_trajectory,
        "config": cmd_config,
    }
    return handlers[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
