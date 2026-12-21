"""`rosettalean-verify` command line interface.

Exit codes:
    0  accepted / command succeeded
    1  tooling error (missing file, bad arguments, unavailable backend)
    2  rejected by policy (violations present)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .admission import run_admission
from .diff import parse_diff
from .manifest import Manifest, ManifestError, load_schema
from .pairs import check_repository
from .preflight import check_files, check_patches
from .rules import RuleSet
from .sandbox import DockerSandbox, LocalSandbox, SandboxConfig, SandboxUnavailable
from .schema import SchemaError, check_schema, validate


def _print_report(report, *, as_json: bool) -> int:
    if as_json:
        print(report.to_json() if hasattr(report, "to_json") else json.dumps(report.to_dict(), indent=2))
    else:
        print(report.render() if hasattr(report, "render") else json.dumps(report.to_dict(), indent=2))
    return 0 if report.ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rosettalean-verify",
        description="RosettaLean admission verifier: static preflight, sandboxed kernel checks and pair conformance.",
    )
    parser.add_argument("--version", action="version", version="rosettalean-verify 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    manifest = sub.add_parser("manifest", help="validate rosettalean.toml")
    manifest.add_argument("--config", default=None, help="path to rosettalean.toml (default: search upwards)")
    manifest.add_argument("--root", default=".", help="repository root to search from")
    manifest.add_argument("--json", action="store_true")

    preflight = sub.add_parser("preflight", help="static admission scan of Lean files or a diff")
    preflight.add_argument("paths", nargs="*", help="Lean files to scan")
    preflight.add_argument("--diff", default=None, help="unified diff file ('-' for stdin)")
    preflight.add_argument("--root", default=".", help="repository root for diff-relative head files")
    preflight.add_argument("--json", action="store_true")

    pairs = sub.add_parser("pairs", help="check paired .lean/.md conformance for a repository")
    pairs.add_argument("--root", default=".")
    pairs.add_argument("--config", default=None)
    pairs.add_argument("--json", action="store_true")

    pr = sub.add_parser("pr", help="run the full admission pipeline on a PR diff")
    pr.add_argument("--root", default=".")
    pr.add_argument("--config", default=None)
    pr.add_argument("--diff", required=True, help="unified diff file ('-' for stdin)")
    pr.add_argument("--base", default=None, help="base revision for statement pinning")
    pr.add_argument("--author", default=None, help="PR author login")
    pr.add_argument("--maintainer", action="store_true", help="treat the author as a maintainer")
    pr.add_argument("--skip-compile", action="store_true")
    pr.add_argument("--allow-local-sandbox", action="store_true", help="accept the non-isolated local backend (dev only)")
    pr.add_argument(
        "--no-require-kernel-types",
        dest="require_kernel_types",
        action="store_false",
        default=True,
        help="skip the sandboxed kernel-level type audit (development only)",
    )
    pr.add_argument("--json", action="store_true")

    verify = sub.add_parser("verify", help="compile Lean files in the sandbox")
    verify.add_argument("files", nargs="+")
    verify.add_argument("--root", default=".")
    verify.add_argument("--config", default=None)
    verify.add_argument("--backend", default="auto", choices=["auto", "docker", "local"])
    verify.add_argument("--timeout", type=int, default=None)
    verify.add_argument("--json", action="store_true")

    info = sub.add_parser("sandbox-info", help="report which compiler backends are available")
    info.add_argument("--config", default=None)
    info.add_argument("--json", action="store_true")

    schema = sub.add_parser("schema", help="validate a JSON document against a bundled or custom schema")
    schema.add_argument("schema_file")
    schema.add_argument("document")
    schema.add_argument("--json", action="store_true")

    return parser


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8")


def _ruleset_from_args(args) -> RuleSet:
    """Admission rules configured by the repository manifest (if one is found)."""
    config = getattr(args, "config", None)
    root = getattr(args, "root", ".")
    try:
        manifest = Manifest.load(config) if config else Manifest.find(root)
    except (ManifestError, OSError):
        return RuleSet()
    return manifest.rule_set()


def cmd_manifest(args) -> int:
    try:
        manifest = Manifest.load(args.config) if args.config else Manifest.find(args.root)
    except ManifestError as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        data = {"ok": True, "config": str(manifest.source_path), "manifest": manifest.raw}
        print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))
    else:
        print(f"manifest OK: {manifest.source_path}")
        print(f"  project:      {manifest.project_name}")
        print(f"  joint:        {manifest.joint_attribution}")
        print(f"  toolchain:    {manifest.toolchain}")
        print(f"  theorems:     {manifest.theorems_root}/")
        print(f"  claim lease:  {manifest.claim_timeout_hours:g}h")
    return 0


def cmd_preflight(args) -> int:
    rule_set = _ruleset_from_args(args)
    if args.diff:
        diff_text = _read(args.diff)
        root = Path(args.root)
        def loader(rel: str):
            candidate = root / rel
            return candidate.read_text(encoding="utf-8") if candidate.is_file() else None
        report = check_patches(parse_diff(diff_text), rule_set=rule_set, head_loader=loader)
    else:
        files = []
        for raw in args.paths:
            files.append((raw, Path(raw).read_text(encoding="utf-8")))
        report = check_files(files, rule_set=rule_set)
    if report.ok and not args.json:
        print(f"preflight passed: {len(report.files_scanned)} file(s), {report.lines_scanned} line(s) scanned")
    return _print_report(report, as_json=args.json)


def cmd_pairs(args) -> int:
    try:
        manifest = Manifest.load(args.config) if args.config else Manifest.find(args.root)
    except ManifestError as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 1
    report = check_repository(args.root, manifest)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"pairs checked: {report.pairs_checked}")
        for violation in report.violations:
            print(violation.render())
    return 0 if report.ok else 2


def cmd_pr(args) -> int:
    diff_text = _read(args.diff)
    try:
        manifest = Manifest.load(args.config) if args.config else Manifest.find(args.root)
    except ManifestError as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 1
    changed = []
    for patch in parse_diff(diff_text):
        for path in patch.touched_paths:
            changed.append(path)
    report = run_admission(
        args.root,
        manifest_path=manifest.source_path,
        diff_text=diff_text,
        base_rev=args.base,
        changed_files=changed,
        author=args.author,
        author_is_maintainer=args.maintainer,
        strict=not args.allow_local_sandbox,
        skip_compile=args.skip_compile,
        require_kernel_types=bool(
            getattr(args, "require_kernel_types", True)
            and not args.skip_compile
            and not args.allow_local_sandbox
        ),
    )
    if args.json:
        print(report.to_json())
    else:
        print(report.render())
    return 0 if report.ok else 2


def cmd_verify(args) -> int:
    try:
        manifest = Manifest.load(args.config) if args.config else Manifest.find(args.root)
    except ManifestError as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 1
    config = SandboxConfig.from_manifest(manifest)
    if args.backend == "docker":
        compiler = DockerSandbox(config)
    elif args.backend == "local":
        compiler = LocalSandbox(timeout_seconds=args.timeout or config.timeout_seconds)
    else:
        from .sandbox import select_compiler

        try:
            compiler = select_compiler(manifest=manifest)
        except SandboxUnavailable as exc:
            print(f"no sandbox available: {exc}", file=sys.stderr)
            return 1
    try:
        result = compiler.compile(args.root, args.files, timeout=args.timeout)
    except SandboxUnavailable as exc:
        print(f"no sandbox available: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        for diagnostic in result.diagnostics:
            print(diagnostic.render())
        print(result.render())
    return 0 if result.ok else 2


def cmd_sandbox_info(args) -> int:
    config = SandboxConfig()
    if args.config:
        try:
            config = SandboxConfig.from_manifest(Manifest.load(args.config))
        except ManifestError as exc:
            print(f"manifest error: {exc}", file=sys.stderr)
            return 1
    docker = DockerSandbox(config)
    local = LocalSandbox(timeout_seconds=config.timeout_seconds)
    payload = {
        "docker": {"available": docker.available(), "image": config.image, "network_enforced": True},
        "local": {"available": local.available(), "network_enforced": False},
        "recommended": "docker" if docker.available() else ("local" if local.available() else "none"),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, indent=2))
    return 0 if payload["recommended"] != "none" else 1


def cmd_schema(args) -> int:
    with open(args.schema_file, "r", encoding="utf-8") as handle:
        schema = json.load(handle)
    try:
        check_schema(schema)
    except SchemaError as exc:
        print(f"schema outside supported subset: {exc}", file=sys.stderr)
        return 1
    with open(args.document, "r", encoding="utf-8") as handle:
        document = json.load(handle)
    errors = validate(document, schema)
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors}, indent=2))
    else:
        for err in errors:
            print(err)
        if not errors:
            print("document OK")
    return 0 if not errors else 2


def main(argv: list[str] | None = None) -> int:
    # Redirected Windows streams may use a legacy code page. Preserve the
    # verdict and escape only characters that the output encoding cannot carry.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and getattr(stream, "errors", None) == "strict":
            stream.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "manifest": cmd_manifest,
        "preflight": cmd_preflight,
        "pairs": cmd_pairs,
        "pr": cmd_pr,
        "verify": cmd_verify,
        "sandbox-info": cmd_sandbox_info,
        "schema": cmd_schema,
    }
    return handlers[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
