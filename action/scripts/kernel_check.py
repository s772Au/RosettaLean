"""Stage 2: kernel-level compilation inside the network-denied sandbox.

Chooses the Docker backend by default. The local backend is only accepted when the
workflow explicitly passes `allow-local-sandbox: true`, and the report records that
network isolation was *not* enforced so reviewers can see the downgrade.
"""

from __future__ import annotations

import os
import sys

from rosettalean_verifier.sandbox import (
    DockerSandbox,
    LocalSandbox,
    SandboxConfig,
    SandboxUnavailable,
    detect_toolchain,
    parse_diagnostics,
)

from common import (  # noqa: E402
    ROOT,
    changed_files,
    emit,
    load_manifest,
    summary,
    write_json,
)


def main() -> int:
    manifest = load_manifest()
    sandbox_mode = os.environ.get("SANDBOX", "docker").strip().lower() or "docker"
    allow_local = os.environ.get("ALLOW_LOCAL", "false").strip().lower() == "true"
    image = os.environ.get("IMAGE", "").strip()

    config = SandboxConfig.from_manifest(manifest)
    if image:
        config.image = image

    targets = [
        path
        for path in changed_files()
        if path.endswith(".lean") and path.startswith(manifest.theorems_root + "/")
    ]
    toolchain_file = detect_toolchain(ROOT)
    stage = {
        "stage": "kernel_check",
        "ok": True,
        "skipped": False,
        "sandbox": sandbox_mode,
        "network_enforced": False,
        "targets": targets,
        "toolchain": {"manifest": manifest.toolchain, "file": toolchain_file},
        "diagnostics": [],
    }

    if toolchain_file and toolchain_file != manifest.toolchain:
        stage["ok"] = False
        stage["diagnostics"].append(
            {
                "severity": "error",
                "message": f"lean-toolchain pins {toolchain_file} but rosettalean.toml declares {manifest.toolchain}",
            }
        )

    if not targets:
        stage["skipped"] = True
        stage["reason"] = "no changed Lean modules"
        path = write_json("kernel.json", stage)
        emit("kernel_report", str(path))
        summary("### RosettaLean kernel check\n\nSkipped: no changed Lean modules.")
        print("kernel check skipped: no changed Lean modules")
        return 0 if stage["ok"] else 1

    compiler = None
    if sandbox_mode in ("docker", "auto"):
        docker = DockerSandbox(config)
        if docker.available():
            compiler = docker
        else:
            stage["docker_unavailable"] = True
    if compiler is None:
        if sandbox_mode == "docker" and not allow_local:
            stage["ok"] = False
            stage["diagnostics"].append(
                {
                    "severity": "error",
                    "message": (
                        "docker sandbox unavailable and allow-local-sandbox is false; "
                        "admission requires a network-isolated backend"
                    ),
                }
            )
            path = write_json("kernel.json", stage)
            emit("kernel_report", str(path))
            summary("### RosettaLean kernel check\n\nFAIL: docker backend unavailable.")
            print("kernel check failed: docker sandbox unavailable")
            return 1
        if sandbox_mode == "local" and not allow_local:
            stage["ok"] = False
            stage["diagnostics"].append(
                {
                    "severity": "error",
                    "message": "sandbox=local requires allow-local-sandbox=true (development only)",
                }
            )
            path = write_json("kernel.json", stage)
            emit("kernel_report", str(path))
            print("kernel check failed: local backend not allowed")
            return 1
        compiler = LocalSandbox(timeout_seconds=config.timeout_seconds)

    if not compiler.available():
        stage["ok"] = False
        stage["diagnostics"].append(
            {"severity": "error", "message": f"{compiler.__class__.__name__} is not installed on this runner"}
        )
        path = write_json("kernel.json", stage)
        emit("kernel_report", str(path))
        print("kernel check failed: compiler backend unavailable")
        return 1

    stage["backend"] = compiler.__class__.__name__
    stage["network_enforced"] = bool(compiler.network_enforced)
    try:
        result = compiler.compile(ROOT, targets, timeout=config.timeout_seconds)
    except SandboxUnavailable as exc:
        stage["ok"] = False
        stage["diagnostics"].append({"severity": "error", "message": f"sandbox unavailable: {exc}"})
        path = write_json("kernel.json", stage)
        emit("kernel_report", str(path))
        print(f"kernel check failed: {exc}")
        return 1

    stage["ok"] = bool(result.ok)
    stage["duration_s"] = round(result.duration_s, 2)
    stage["timed_out"] = result.timed_out
    stage["diagnostics"] = [diagnostic.to_dict() for diagnostic in result.diagnostics]
    stage["commands"] = result.commands
    if not stage["network_enforced"]:
        stage["warning"] = "local backend: network isolation was not enforced"

    for diagnostic in stage["diagnostics"]:
        if diagnostic.get("severity") == "error":
            file = diagnostic.get("file", "")
            line = diagnostic.get("line", 0)
            message = str(diagnostic.get("message", "")).replace("\n", " ")
            if file and line:
                print(f"::error file={file},line={line}::{message}")
            else:
                print(f"::error::{message}")

    path = write_json("kernel.json", stage)
    emit("kernel_report", str(path))
    lines = [
        "### RosettaLean kernel check",
        "",
        f"* backend: {stage['backend']}",
        f"* network enforced: {stage['network_enforced']}",
        f"* modules: {', '.join(targets)}",
        f"* result: {'PASS' if stage['ok'] else 'FAIL'} ({stage.get('duration_s', 0)}s)",
    ]
    if stage.get("warning"):
        lines.append(f"* warning: {stage['warning']}")
    summary("\n".join(lines))
    print(f"kernel check {'passed' if stage['ok'] else 'failed'} ({stage['backend']})")
    return 0 if stage["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
