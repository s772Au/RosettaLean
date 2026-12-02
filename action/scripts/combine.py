"""Combine the stage reports into one machine-readable admission artifact."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from common import REPORT_DIR, emit, read_json, summary, write_json

STAGE_FILES = {
    "static_admission": "static-admission.json",
    "kernel_check": "kernel.json",
    "attribution": "attribution.json",
}


def main() -> int:
    stages = {}
    ok = True
    for key, filename in STAGE_FILES.items():
        payload = read_json(filename)
        if payload is None:
            stages[key] = {"status": "missing"}
            ok = False
            continue
        if payload.get("skipped"):
            status = "skipped"
        elif payload.get("ok"):
            status = "passed"
        else:
            status = "failed"
            ok = False
        stages[key] = {"status": status, "report": filename}

    report = {
        "ok": ok,
        "generated_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pr": os.environ.get("IS_PR", "").lower() == "true",
        "stages": stages,
        "artifacts": {
            "dag": str(REPORT_DIR / "dag.json") if (REPORT_DIR / "dag.json").is_file() else None,
            "preview": str(REPORT_DIR / "preview.md") if (REPORT_DIR / "preview.md").is_file() else None,
            "contributor_block": str(REPORT_DIR / "contributor-block.md")
            if (REPORT_DIR / "contributor-block.md").is_file()
            else None,
        },
    }
    path = write_json("admission.json", report)
    emit("report", str(path))
    lines = ["### RosettaLean admission report", ""]
    for stage, info in stages.items():
        lines.append(f"* {stage}: {info['status']}")
    lines.append("")
    lines.append(f"Overall: {'PASS' if ok else 'FAIL'}")
    summary("\n".join(lines))
    print(json.dumps(report, indent=2))
    # The individual stages own the job status; this step is purely informational.
    return 0


if __name__ == "__main__":
    sys.exit(main())
