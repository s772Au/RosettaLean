#!/usr/bin/env python3
"""In-container entrypoint: copy /src into a writable tmpfs, compile, report JSON.

The container filesystem is read-only apart from /work and /tmp, and docker is
started with --network=none. This script is intentionally dependency-free so the
image only needs Python 3, elan and the Lean toolchain.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

REPORT_BEGIN = "ROSETTALEAN_REPORT_BEGIN"
REPORT_END = "ROSETTALEAN_REPORT_END"
IGNORE = shutil.ignore_patterns(".git", "*.olean", "*.ilean", "*.trace")


def _toolchain() -> str | None:
    path = "/src/lean-toolchain"
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def main(argv: list[str]) -> int:
    files = argv[1:]
    timeout = float(os.environ.get("ROSETTALEAN_LEAN_TIMEOUT", "900"))
    workdir = tempfile.mkdtemp(dir="/work", prefix="repo-")
    started = time.time()
    try:
        shutil.copytree("/src", workdir, symlinks=False, ignore=IGNORE, dirs_exist_ok=True)
    except OSError as exc:
        report = {
            "ok": False,
            "toolchain": _toolchain(),
            "results": [
                {"file": "<copy>", "exit_code": 126, "stdout": "", "stderr": f"copy failed: {exc}", "duration_s": 0}
            ],
            "duration_s": time.time() - started,
        }
        _emit(report)
        return 1

    env = {
        "PATH": os.environ.get("PATH", "/opt/elan/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/tmp",
        "ELAN_HOME": os.environ.get("ELAN_HOME", "/opt/elan"),
        "LEAN_ABORT_ON_PANIC": "1",
        "LEAN_NUM_THREADS": "1",
    }
    results = []
    ok = True
    for rel in files:
        target = os.path.join(workdir, rel)
        if not os.path.isfile(target):
            results.append(
                {
                    "file": rel,
                    "exit_code": 126,
                    "stdout": "",
                    "stderr": f"error: compile target not found in sandbox: {rel}",
                    "duration_s": 0.0,
                }
            )
            ok = False
            continue
        t0 = time.time()
        try:
            proc = subprocess.run(
                ["lake", "env", "lean", rel],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
            code, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            code, out, err = 124, "", f"error: compilation timed out after {timeout:g}s"
        except OSError as exc:
            code, out, err = 127, "", f"error: cannot execute lake: {exc}"
        if code != 0:
            ok = False
        results.append(
            {
                "file": rel,
                "exit_code": code,
                "stdout": out,
                "stderr": err,
                "duration_s": round(time.time() - t0, 3),
            }
        )
    report = {
        "ok": ok,
        "toolchain": _toolchain(),
        "results": results,
        "duration_s": round(time.time() - started, 3),
    }
    _emit(report)
    shutil.rmtree(workdir, ignore_errors=True)
    return 0 if ok else 1


def _emit(report: dict) -> None:
    sys.stdout.write("\n" + REPORT_BEGIN + "\n")
    sys.stdout.write(json.dumps(report))
    sys.stdout.write("\n" + REPORT_END + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
