"""rosettalean-cli: the volunteer-facing entry point.

    rosettalean-cli init           write a local configuration (never leaves the machine)
    rosettalean-cli run            claim an issue, formalise, verify locally, open a PR
    rosettalean-cli verify-local   run the admission pipeline on a local checkout
    rosettalean-cli translate      run NL -> Lean locally, without publishing
    rosettalean-cli status         show the redacted configuration and candidate issues
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rosettalean_translator.formalize import FormalizationRequest, RepoCompiler
from rosettalean_translator.pipeline import TranslationPipeline
from rosettalean_translator.providers import RouterConfig
from rosettalean_translator.rag import MathlibIndex, build_corpus_from_lean_files, discover_lean_files
from rosettalean_verifier.admission import run_admission
from rosettalean_verifier.manifest import Manifest

from .config import ConfigError, GitHubConfig, IdentitySettings, RepositoryConfig, TranslatorSettings, WorkerConfig, WorkerSettings
from .github import GitHubClient, GitHubError
from .runner import WorkerRunner, parse_issue_metadata


def _load_config(args) -> WorkerConfig:
    try:
        return WorkerConfig.load(args.config)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def cmd_init(args) -> int:
    path = Path(args.config) if args.config else Path.cwd() / ".rosettalean" / "worker.toml"
    if path.is_file() and not args.force:
        print(f"{path} already exists; pass --force to overwrite", file=sys.stderr)
        return 1
    token = args.token or ""
    login = args.login or ""
    fork_owner = args.fork_owner or login
    translator = TranslatorSettings(
        base_url=args.base_url or "https://api.openai.com/v1",
        api_key=args.api_key or "",
        reasoning_model=args.reasoning_model or args.model or "",
        execution_model=args.execution_model or args.model or "",
        index_path=args.index or "",
    )
    config = WorkerConfig(
        path=path,
        github=GitHubConfig(
            token=token,
            api=args.api or "https://api.github.com",
            login=login,
            fork_owner=fork_owner,
        ),
        repository=RepositoryConfig(
            owner=args.owner or "",
            name=args.repo or "",
            clone_url=args.clone_url or "",
            default_branch=args.default_branch,
        ),
        translator=translator,
        identity=IdentitySettings(name=args.name or login, email=args.email or ""),
        worker=WorkerSettings(
            poll_interval_seconds=args.poll_interval,
            poll_timeout_seconds=args.poll_timeout,
            verifier_backend=args.verifier_backend,
            extractor_backend=args.extractor_backend,
        ),
    )
    if args.check and token and login:
        client = GitHubClient(config.github)
        try:
            data = client.get_authenticated_user()
        except GitHubError as exc:
            print(f"GitHub authentication failed: {exc}", file=sys.stderr)
            return 1
        if data.get("login") and not login:
            config.github.login = str(data["login"])
            config.github.fork_owner = config.github.login
    tried = False
    try:
        config.validate(require_translator=True)
    except ConfigError as exc:
        # Still write the file so the volunteer can fill in missing values.
        print(f"note: {exc}", file=sys.stderr)
    saved = config.save(path)
    print(f"configuration written to {saved}")
    print("This file contains credentials: it is git-ignored, keep it private.")
    print("Add it to .gitignore: .rosettalean/worker.toml")
    return 0


def cmd_run(args) -> int:
    config = _load_config(args)
    if args.index:
        config.translator.index_path = args.index
    runner = WorkerRunner(
        config,
        workspace_root=args.workspace,
        extractor_backend=args.extractor_backend,
        comment_on_failure=not args.no_failure_comment,
    )
    results = runner.run(
        only_issue=args.issue,
        max_issues=args.max_issues,
        loop=args.loop,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps([result.to_dict() for result in results], indent=2, ensure_ascii=False))
    else:
        for result in results:
            print(f"issue #{result.issue}: {result.status} -- {result.message}")
            for warning in result.warnings:
                print(f"  warning: {warning}")
    return 0 if all(result.ok or result.status in ("claim_lost", "claim_timeout") for result in results) else 2


def cmd_verify_local(args) -> int:
    root = Path(args.repo).resolve()
    try:
        manifest = Manifest.load(args.config_manifest) if args.config_manifest else Manifest.find(root)
    except Exception as exc:  # noqa: BLE001
        print(f"manifest error: {exc}", file=sys.stderr)
        return 1
    diff_text = None
    base_rev = args.base
    if args.diff:
        diff_text = Path(args.diff).read_text(encoding="utf-8") if args.diff != "-" else sys.stdin.read()
    elif base_rev:
        import subprocess

        process = subprocess.run(
            ["git", "diff", "--no-color", "--no-ext-diff", "--find-renames", base_rev],
            cwd=str(root),
            capture_output=True,
            text=True,
        )
        diff_text = process.stdout
    changed = [str(item) for item in (args.files or [])]
    report = run_admission(
        root,
        manifest_path=manifest.source_path,
        diff_text=diff_text,
        base_rev=base_rev,
        changed_files=changed,
        strict=not args.allow_local_sandbox,
        skip_compile=args.skip_compile,
        compiler_preference=args.verifier_backend,
    )
    if args.json:
        print(report.to_json())
    else:
        print(report.render())
    return 0 if report.ok else 2


def cmd_translate(args) -> int:
    config = _load_config(args)
    settings = config.translator
    router_config = RouterConfig(
        base_url=settings.base_url,
        reasoning_model=settings.reasoning_model or settings.execution_model,
        execution_model=settings.execution_model or settings.reasoning_model,
        api_key=settings.api_key,
        temperature=settings.temperature,
        max_tokens=settings.max_tokens,
        timeout=settings.timeout,
    )
    index = MathlibIndex([])
    if settings.index_path and Path(settings.index_path).expanduser().is_file():
        index = MathlibIndex.from_jsonl(Path(settings.index_path).expanduser())
    pipeline = TranslationPipeline.from_config(router_config, index, max_repair_rounds=args.max_repair_rounds)
    repo_root = Path(args.repo).resolve() if args.repo else None
    compiler = None
    if repo_root is not None:
        manifest = Manifest.find(repo_root)
        try:
            from rosettalean_verifier.sandbox import select_compiler

            compiler = RepoCompiler(repo_root, select_compiler(prefer=args.verifier_backend, manifest=manifest))
            pipeline.compiler = compiler
        except Exception as exc:  # noqa: BLE001
            print(f"warning: local kernel check unavailable ({exc})", file=sys.stderr)
    context = Path(args.context).read_text(encoding="utf-8")
    request = FormalizationRequest(
        theorem_id=args.theorem_id,
        lean_name=args.lean_name,
        nl_statement=args.statement,
        lean_file=args.lean_file,
        context_source=context,
        source_ref=args.source_ref or "",
    )
    result = pipeline.formalize(request)
    if args.out:
        Path(args.out).write_text(result.lean_source, encoding="utf-8")
        print(f"wrote {args.out}")
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(result.summary())
        if not args.out and result.lean_source:
            print(result.lean_source)
    return 0 if result.ok else 2


def cmd_status(args) -> int:
    config = _load_config(args)
    print(json.dumps(config.redacted(), indent=2, ensure_ascii=False))
    if not args.no_network:
        try:
            client = GitHubClient(config.github)
            login = client.get_authenticated_login()
            print(f"authenticated as @{login}")
            runner = WorkerRunner(config, client=client)
            issues = runner.select_issues(limit=args.limit)
            print(f"candidate issues: {len(issues)}")
            for issue in issues:
                metadata = parse_issue_metadata(issue.body)
                print(f"  #{issue.number} {metadata.get('theorem_id')} ({issue.title})")
        except (GitHubError, ConfigError) as exc:
            print(f"network check failed: {exc}", file=sys.stderr)
            return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rosettalean-cli",
        description="RosettaLean edge worker: claim, formalise, verify locally and open a pull request.",
    )
    parser.add_argument("--config", default=None, help="path to worker.toml")
    parser.add_argument("--version", action="version", version="rosettalean-cli 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create a local worker configuration")
    init.add_argument("--token", default=None, help="GitHub PAT (or set ROSETTALEAN_GITHUB_TOKEN)")
    init.add_argument("--login", default=None)
    init.add_argument("--fork-owner", default=None)
    init.add_argument("--api", default="https://api.github.com")
    init.add_argument("--owner", default=None, help="upstream repository owner")
    init.add_argument("--repo", default=None, help="upstream repository name")
    init.add_argument("--clone-url", default=None)
    init.add_argument("--default-branch", default="main")
    init.add_argument("--base-url", default=None, help="OpenAI-compatible base URL")
    init.add_argument("--api-key", default=None)
    init.add_argument("--model", default=None)
    init.add_argument("--reasoning-model", default=None)
    init.add_argument("--execution-model", default=None)
    init.add_argument("--index", default=None)
    init.add_argument("--name", default=None, help="git author name")
    init.add_argument("--email", default=None, help="git author email")
    init.add_argument("--poll-interval", type=int, default=30)
    init.add_argument("--poll-timeout", type=int, default=900)
    init.add_argument("--verifier-backend", default="auto", choices=["auto", "docker", "local"])
    init.add_argument("--extractor-backend", default="auto", choices=["auto", "lean", "source"])
    init.add_argument("--check", action="store_true", help="validate the token against the GitHub API")
    init.add_argument("--force", action="store_true")

    run = sub.add_parser("run", help="claim an issue and open a PR once verified")
    run.add_argument("--issue", type=int, default=None)
    run.add_argument("--max-issues", type=int, default=1)
    run.add_argument("--loop", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--workspace", default=None)
    run.add_argument("--index", default=None)
    run.add_argument("--verifier-backend", default="auto", choices=["auto", "docker", "local"])
    run.add_argument("--extractor-backend", default="auto", choices=["auto", "lean", "source"])
    run.add_argument("--no-failure-comment", action="store_true")
    run.add_argument("--json", action="store_true")

    verify = sub.add_parser("verify-local", help="run the admission pipeline on a local checkout")
    verify.add_argument("--repo", required=True)
    verify.add_argument("--base", default=None, help="base revision for statement pinning")
    verify.add_argument("--diff", default=None, help="unified diff file ('-' for stdin)")
    verify.add_argument("--files", nargs="*", default=None)
    verify.add_argument("--config-manifest", default=None)
    verify.add_argument("--verifier-backend", default="auto", choices=["auto", "docker", "local"])
    verify.add_argument("--allow-local-sandbox", action="store_true")
    verify.add_argument("--skip-compile", action="store_true")
    verify.add_argument("--json", action="store_true")

    translate = sub.add_parser("translate", help="run NL -> Lean locally without publishing")
    translate.add_argument("--lean-file", required=True)
    translate.add_argument("--lean-name", required=True)
    translate.add_argument("--theorem-id", required=True)
    translate.add_argument("--statement", required=True)
    translate.add_argument("--context", required=True)
    translate.add_argument("--repo", default=None)
    translate.add_argument("--source-ref", default=None)
    translate.add_argument("--out", default=None)
    translate.add_argument("--max-repair-rounds", type=int, default=3)
    translate.add_argument("--verifier-backend", default="auto", choices=["auto", "docker", "local"])
    translate.add_argument("--json", action="store_true")

    status = sub.add_parser("status", help="show the redacted configuration and candidate issues")
    status.add_argument("--limit", type=int, default=5)
    status.add_argument("--no-network", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "init": cmd_init,
        "run": cmd_run,
        "verify-local": cmd_verify_local,
        "translate": cmd_translate,
        "status": cmd_status,
    }
    return handlers[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
