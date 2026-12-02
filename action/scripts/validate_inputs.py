"""Contract v1.0: fail-closed validation of the composite action inputs.

The workflow evaluates this script before any other mode-specific step, so an
unknown `mode`, `sandbox` or malformed boolean input aborts the job instead of
silently falling through to a default. The canonical values are re-emitted as
step outputs so every downstream step reads the same normalised value.
"""

from __future__ import annotations

import os
import sys

from common import emit, summary

VALID_MODES = ("verify", "claim", "claim-gc", "attribution-sync")
VALID_SANDBOX_MODES = ("docker", "auto", "local")
BOOLEAN_VALUES = ("true", "false")


def _boolean(name: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value not in BOOLEAN_VALUES:
        raise ValueError(f"{name} must be 'true' or 'false', got {raw!r}")
    return value == "true"


def main() -> int:
    errors: list[str] = []

    mode = (os.environ.get("MODE") or "verify").strip().lower() or "verify"
    if mode not in VALID_MODES:
        errors.append(f"unsupported mode {mode!r}; expected one of {', '.join(VALID_MODES)}")

    sandbox = (os.environ.get("SANDBOX") or "docker").strip().lower() or "docker"
    if sandbox not in VALID_SANDBOX_MODES:
        errors.append(
            f"unsupported sandbox {sandbox!r}; expected one of {', '.join(VALID_SANDBOX_MODES)}"
        )

    allow_local = False
    try:
        allow_local = _boolean("ALLOW_LOCAL", os.environ.get("ALLOW_LOCAL") or "false")
    except ValueError as exc:
        errors.append(str(exc))

    if errors:
        for message in errors:
            print(f"::error::{message}")
        print("invalid action inputs; refusing to continue")
        summary("### RosettaLean input validation\n\nFAIL\n\n" + "\n".join(f"* {m}" for m in errors))
        return 1

    emit("mode", mode)
    emit("sandbox", sandbox)
    emit("allow-local", "true" if allow_local else "false")
    print(f"action mode={mode} sandbox={sandbox} allow_local={allow_local}")
    summary(
        "### RosettaLean input validation\n\n"
        f"* mode: {mode}\n"
        f"* sandbox: {sandbox}\n"
        f"* allow-local: {'true' if allow_local else 'false'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
