"""Contract v1.0 summary step: one machine-readable verdict for every mode.

Always runs last (even when an earlier stage failed). It reads only the report
JSONs that its mode requires, aggregates the four stable action outputs and fails
closed when a required report is missing:

| mode | required reports | checked counts |
| --- | --- | --- |
| verify | static-admission.json, kernel.json | changed files checked by the static stages |
| claim | claim.json | issues whose comment timeline was inspected |
| claim-gc | claim-gc.json | claimed issues scanned |
| attribution-sync | attribution-sync.json | changed Lean files examined |

Outputs: `verdict` (pass|fail), `checked`, `sorry-count` (kernel sorry warnings
plus preflight sorry violations), `changed-paths` (JSON list).
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any

from common import changed_files, emit, read_json, summary, write_json

VALID_MODES = ("verify", "claim", "claim-gc", "attribution-sync")
REQUIRED_REPORTS: dict[str, tuple[str, ...]] = {
    "verify": ("static-admission.json", "kernel.json", "attribution.json"),
    "claim": ("claim.json",),
    "claim-gc": ("claim-gc.json",),
    "attribution-sync": ("attribution-sync.json",),
}
KNOWN_REPORTS = (
    "static-admission.json",
    "kernel.json",
    "attribution.json",
    "claim.json",
    "claim-gc.json",
    "attribution-sync.json",
)


def _report_ok(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("ok") is True


def _status(payload: Any) -> str:
    if payload is None:
        return "missing"
    if not isinstance(payload, dict):
        return "invalid"
    if payload.get("skipped"):
        return "skipped"
    return "passed" if payload.get("ok") is True else "failed"


def _aggregate_changed_paths(payloads: dict[str, Any]) -> list[str]:
    files = changed_files()
    if files:
        return files
    for name in KNOWN_REPORTS:
        payload = payloads.get(name)
        if not isinstance(payload, dict):
            continue
        value = payload.get("changed_paths")
        if isinstance(value, list) and value:
            return [str(item) for item in value]
    kernel = payloads.get("kernel.json")
    if isinstance(kernel, dict) and kernel.get("targets"):
        return [str(item) for item in kernel["targets"]]
    return []


def _checked(mode: str, payloads: dict[str, Any], changed_paths: list[str]) -> int:
    if mode == "verify":
        if changed_paths:
            return len(changed_paths)
        kernel = payloads.get("kernel.json")
        if isinstance(kernel, dict):
            return len(kernel.get("targets") or [])
        return 0
    for name in REQUIRED_REPORTS[mode]:
        payload = payloads.get(name)
        if isinstance(payload, dict):
            try:
                return int(payload.get("checked") or 0)
            except (TypeError, ValueError):
                return 0
    return 0


def _sorry_count(payloads: dict[str, Any]) -> int:
    total = 0
    kernel = payloads.get("kernel.json")
    if isinstance(kernel, dict):
        warnings = kernel.get("sorry_warnings")
        if isinstance(warnings, list):
            total += len(warnings)
    static = payloads.get("static-admission.json")
    if isinstance(static, dict):
        for stage in static.get("stages") or []:
            if not isinstance(stage, dict) or stage.get("name") != "preflight":
                continue
            for violation in stage.get("violations") or []:
                if isinstance(violation, dict) and violation.get("rule") == "sorry":
                    total += 1
    return total


def _finish(report: dict[str, Any], code: int) -> int:
    changed_paths = report.get("changed_paths") or []
    emit("verdict", str(report.get("verdict", "fail")))
    emit("checked", str(report.get("checked", 0)))
    emit("sorry-count", str(report.get("sorry_count", 0)))
    emit("changed-paths", json.dumps(changed_paths, ensure_ascii=False))
    path = write_json("summarize.json", report)

    lines = [
        "### RosettaLean summary",
        "",
        f"* mode: {report.get('mode')}",
        f"* verdict: {'PASS' if report.get('verdict') == 'pass' else 'FAIL'}",
        f"* checked: {report.get('checked', 0)}",
        f"* sorry count: {report.get('sorry_count', 0)}",
        f"* changed paths: {len(changed_paths)}",
        "",
    ]
    if report.get("rsi_status"):
        lines.append(f"* RSI gates: {report['rsi_status']}")
    for name, status in (report.get("stages") or {}).items():
        lines.append(f"* {name}: {status}")
    for message in report.get("errors") or []:
        lines.append(f"* error: {message}")
    lines.append("")
    lines.append(f"* report: {path}")
    summary("\n".join(lines))
    for message in report.get("errors") or []:
        print(f"::error::{message}")
    print(
        f"summary: mode={report.get('mode')} verdict={report.get('verdict')}"
        f" checked={report.get('checked')} sorry-count={report.get('sorry_count')}"
    )
    return code


def main() -> int:
    report: dict[str, Any] = {
        "stage": "summarize",
        "mode": (os.environ.get("MODE") or "verify").strip().lower() or "verify",
        "ok": False,
        "verdict": "fail",
        "checked": 0,
        "sorry_count": 0,
        "changed_paths": [],
        "stages": {},
        "errors": [],
    }
    try:
        mode = report["mode"]
        if mode not in VALID_MODES:
            report["errors"].append(
                f"unknown mode {mode!r}; expected one of {', '.join(VALID_MODES)}"
            )
            return _finish(report, 1)

        payloads: dict[str, Any] = {}
        for name in KNOWN_REPORTS:
            payloads[name] = read_json(name)
        report["stages"] = {name: _status(payloads[name]) for name in KNOWN_REPORTS}
        report["changed_paths"] = _aggregate_changed_paths(payloads)

        missing = [name for name in REQUIRED_REPORTS[mode] if payloads.get(name) is None]
        for name in missing:
            report["errors"].append(f"required report {name!r} is missing for mode {mode!r}")
        for name in REQUIRED_REPORTS[mode]:
            payload = payloads.get(name)
            if payload is not None and not _report_ok(payload):
                report["errors"].append(f"report {name!r} does not report success")
        if mode == "verify":
            attribution = payloads.get("attribution.json")
            if isinstance(attribution, dict):
                rsi = attribution.get("rsi")
                if isinstance(rsi, dict) and rsi.get("status"):
                    report["rsi_status"] = str(rsi.get("status"))
                if not _report_ok(attribution):
                    failed_rsi = isinstance(rsi, dict) and rsi.get("ok") is False
                    report["errors"].append(
                        "report 'attribution.json' does not report success ("
                        + ("RSI integrity gates failed)" if failed_rsi else "attribution freshness failed)")
                    )

        report["checked"] = _checked(mode, payloads, report["changed_paths"])
        report["sorry_count"] = _sorry_count(payloads)
        report["verdict"] = "pass" if not report["errors"] and not missing else "fail"
        report["ok"] = report["verdict"] == "pass"
        return _finish(report, 0 if report["ok"] else 1)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - any crash is a failing verdict
        traceback.print_exc()
        report["errors"].append("summarize.py crashed; reporting a failing verdict")
        report["verdict"] = "fail"
        report["ok"] = False
        try:
            return _finish(report, 1)
        except Exception:  # noqa: BLE001
            print("::error::summarize.py crashed and could not write its outputs")
            return 1


if __name__ == "__main__":
    sys.exit(main())
