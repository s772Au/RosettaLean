"""Stage: kernel-level compilation + axiom audit inside the network-denied sandbox.

Fail-closed rules enforced here (red-team findings P0-01/P0-03):

* the `sandbox` input is a whitelist (`docker`, `auto`, `local`); any other value
  (for example the GitHub default `"true"`) aborts instead of falling open;
* the local backend is only instantiated when `allow-local` is true and the mode
  explicitly names `local` or `auto`;
* a zero compiler exit code is not sufficient: sorry warnings and the `#print
  axioms` kernel audit must both pass, and the elaborated type of every pinned
  declaration is compared between base and head when a Lean backend is available.
"""

from __future__ import annotations

import json
import os
import sys
import traceback

from rosettalean_verifier.sandbox import (
    DockerSandbox,
    LocalSandbox,
    SandboxConfig,
    SandboxUnavailable,
    axiom_targets_for_sources,
    detect_toolchain,
)
from rosettalean_verifier.signature import compare_kernel_types, parse_declarations

from common import (  # noqa: E402
    ROOT,
    base_loader,
    changed_files,
    emit,
    emit_annotations,
    head_loader,
    load_manifest,
    read_json,
    summary,
    write_json,
)

VALID_SANDBOX_MODES = ("docker", "auto", "local")


def _fail(stage: dict, message: str, *, code: int = 1) -> int:
    stage["ok"] = False
    stage["diagnostics"].append({"severity": "error", "file": "", "line": 0, "message": message})
    path = write_json("kernel.json", stage)
    emit("kernel_report", str(path))
    emit("verdict", "fail")
    emit_annotations({"stages": []})
    print(f"::error::{message}")
    print(f"kernel check failed: {message}")
    return code


def _sandbox_type_provider(compiler):
    """Kernel type provider that elaborates base/head code inside Docker only."""
    extract = getattr(compiler, "kernel_type_signature", None)
    if not callable(extract) or not getattr(compiler, "network_enforced", False):
        return None
    meta_lib = None
    try:
        from rosettalean_meta.driver import ensure_lean_meta

        meta_lib = ensure_lean_meta()
    except Exception:  # noqa: BLE001 - no host lake: use the image-baked library
        meta_lib = None

    def provider(relative: str, source: str, name: str):
        return extract(ROOT, relative, source, name, meta_lib_dir=meta_lib)

    return provider


def _kernel_type_diagnostics(
    targets: list[str], require: bool, compiler
) -> tuple[list[dict], bool]:
    diagnostics: list[dict] = []
    provider = _sandbox_type_provider(compiler)
    base_sha = os.environ.get("BASE_SHA", "").strip()
    if provider is None:
        if require:
            diagnostics.append(
                {
                    "severity": "error",
                    "file": "",
                    "line": 0,
                    "message": (
                        "kernel type audit required but no sandboxed Lean backend is available; "
                        "host lake execution of PR-head code is forbidden"
                    ),
                }
            )
        return diagnostics, False
    if not base_sha:
        return diagnostics, False
    for relative in targets:
        head_source = head_loader(relative)
        base_source = base_loader(relative)
        if not head_source or not base_source:
            continue
        try:
            base_names = {decl.name for decl in parse_declarations(base_source)}
            head_names = {decl.name for decl in parse_declarations(head_source)}
            shared = sorted(base_names & head_names)
            for name in shared:
                base_type = provider(relative, base_source, name)
                head_type = provider(relative, head_source, name)
                if base_type is None or head_type is None:
                    diagnostics.append(
                        {
                            "severity": "error" if require else "warning",
                            "file": relative,
                            "line": 0,
                            "message": f"kernel type audit could not elaborate {name} at both revisions",
                        }
                    )
                    continue
                if not compare_kernel_types(base_type, head_type):
                    diagnostics.append(
                        {
                            "severity": "error",
                            "file": relative,
                            "line": 0,
                            "message": f"elaborated type of {name} differs between base and head",
                        }
                    )
        except Exception as exc:  # noqa: BLE001 - Lean backend failures are rejections
            diagnostics.append(
                {
                    "severity": "error" if require else "warning",
                    "file": relative,
                    "line": 0,
                    "message": f"kernel type audit crashed: {type(exc).__name__}: {exc}",
                }
            )
    return diagnostics, True


def main() -> int:
    manifest = load_manifest()
    sandbox_mode = os.environ.get("SANDBOX", "docker").strip().lower() or "docker"
    allow_local = os.environ.get("ALLOW_LOCAL", "false").strip().lower() == "true"
    require_types = os.environ.get("REQUIRE_KERNEL_TYPES", "true").strip().lower() != "false"
    image = os.environ.get("IMAGE", "").strip()

    stage = {
        "stage": "kernel_check",
        "ok": True,
        "skipped": False,
        "sandbox": sandbox_mode,
        "network_enforced": False,
        "targets": [],
        "toolchain": {"manifest": manifest.toolchain, "file": detect_toolchain(ROOT)},
        "diagnostics": [],
        "axiom_targets": {},
        "axiom_audit": [],
        "sorry_warnings": [],
        "kernel_type_audit": "unavailable",
    }

    # Fail closed before any backend decision: unknown values never fall through.
    if sandbox_mode not in VALID_SANDBOX_MODES:
        return _fail(
            stage,
            f"unsupported sandbox value {sandbox_mode!r}; expected one of {', '.join(VALID_SANDBOX_MODES)}",
        )

    config = SandboxConfig.from_manifest(manifest)
    if image:
        config.image = image

    targets = [path for path in changed_files() if path.endswith(".lean") and (ROOT / path).is_file()]
    stage["targets"] = targets
    toolchain_file = stage["toolchain"]["file"]
    if toolchain_file and toolchain_file != manifest.toolchain:
        stage["ok"] = False
        stage["diagnostics"].append(
            {
                "severity": "error",
                "file": "lean-toolchain",
                "line": 1,
                "message": f"lean-toolchain pins {toolchain_file} but rosettalean.toml declares {manifest.toolchain}",
            }
        )

    if not targets:
        stage["skipped"] = True
        stage["reason"] = "no changed Lean modules"
        path = write_json("kernel.json", stage)
        emit("kernel_report", str(path))
        emit("verdict", "pass")
        emit("sorry-count", "0")
        emit("checked", "0")
        summary("### RosettaLean kernel check\n\nSkipped: no changed Lean modules.")
        print("kernel check skipped: no changed Lean modules")
        return 0 if stage["ok"] else 1

    sources = {}
    for relative in targets:
        text = head_loader(relative)
        if text is not None:
            sources[relative] = text
    axiom_targets = axiom_targets_for_sources(sources)
    stage["axiom_targets"] = axiom_targets

    compiler = None
    if sandbox_mode in ("docker", "auto"):
        docker = DockerSandbox(config)
        if docker.available():
            compiler = docker
        else:
            stage["docker_unavailable"] = True
    if compiler is None:
        if not allow_local:
            return _fail(
                stage,
                "no network-isolated sandbox backend available and allow-local is false; "
                "set allow-local only for development",
            )
        if sandbox_mode not in ("local", "auto"):
            return _fail(stage, "local backend requested without sandbox=local/auto")
        compiler = LocalSandbox(timeout_seconds=config.timeout_seconds)

    if not compiler.available():
        return _fail(stage, f"{compiler.__class__.__name__} is not installed on this runner")

    stage["backend"] = compiler.__class__.__name__
    stage["network_enforced"] = bool(compiler.network_enforced)
    if not stage["network_enforced"]:
        stage["warning"] = "local backend: network isolation was not enforced"

    type_diagnostics, type_executed = _kernel_type_diagnostics(targets, require_types, compiler)
    if type_executed:
        has_error = any(d.get("severity") == "error" for d in type_diagnostics)
        stage["kernel_type_audit"] = "failed" if has_error else "passed"
    else:
        stage["kernel_type_audit"] = "unavailable"
    stage["diagnostics"].extend(type_diagnostics)

    try:
        result = compiler.compile(
            ROOT, targets, timeout=config.timeout_seconds, axiom_targets=axiom_targets
        )
    except SandboxUnavailable as exc:
        return _fail(stage, f"sandbox unavailable: {exc}")

    stage["duration_s"] = round(result.duration_s, 2)
    stage["timed_out"] = result.timed_out
    stage["diagnostics"].extend(diagnostic.to_dict() for diagnostic in result.diagnostics)
    stage["commands"] = result.commands
    stage["axiom_audit"] = result.axiom_audit
    stage["sorry_warnings"] = result.sorry_warnings
    if not result.ok:
        stage["ok"] = False
    for entry in result.axiom_audit:
        if entry.get("ok"):
            continue
        stage["diagnostics"].append(
            {
                "severity": "error",
                "file": str(entry.get("file") or ""),
                "line": 0,
                "message": "axiom audit rejected "
                + str(entry.get("declaration"))
                + ": "
                + str(entry.get("raw", "")),
            }
        )
    for warning in result.sorry_warnings:
        stage["diagnostics"].append(
            {"severity": "error", "file": "", "line": 0, "message": warning}
        )
    if any(d.get("severity") == "error" for d in stage["diagnostics"]):
        stage["ok"] = False

    for diagnostic in stage["diagnostics"]:
        if diagnostic.get("severity") != "error":
            continue
        file = diagnostic.get("file", "")
        line = int(diagnostic.get("line") or 0)
        message = str(diagnostic.get("message", "")).replace("\n", " ")
        if file and line:
            print(f"::error file={file},line={line}::{message}")
        else:
            print(f"::error::{message}")

    path = write_json("kernel.json", stage)
    emit("kernel_report", str(path))
    emit("verdict", "pass" if stage["ok"] else "fail")
    emit("sorry-count", str(len(stage["sorry_warnings"])))
    emit("checked", str(len(targets)))
    emit("changed-paths", json.dumps(changed_files()))
    lines = [
        "### RosettaLean kernel check",
        "",
        f"* backend: {stage.get('backend', 'none')}",
        f"* network enforced: {stage['network_enforced']}",
        f"* modules: {len(targets)}",
        f"* axiom-audited declarations: {len(stage['axiom_audit'])}",
        f"* kernel type audit: {stage['kernel_type_audit']}",
        f"* result: {'PASS' if stage['ok'] else 'FAIL'} ({stage.get('duration_s', 0)}s)",
    ]
    if stage.get("warning"):
        lines.append(f"* warning: {stage['warning']}")
    summary("\n".join(lines))
    emit_annotations({"stages": [{"violations": [d for d in stage["diagnostics"] if d.get("severity") == "error"]}]})
    print(f"kernel check {'passed' if stage['ok'] else 'failed'} ({stage.get('backend', 'none')})")
    return 0 if stage["ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - any crash is a FAIL, never a silent pass
        traceback.print_exc()
        print("::error::kernel_check.py crashed; treating the job as failed")
        try:
            write_json("kernel.json", {"stage": "kernel_check", "ok": False, "diagnostics": [{"severity": "error", "message": "kernel_check crashed"}]})
        except Exception:  # noqa: BLE001
            pass
        sys.exit(1)
