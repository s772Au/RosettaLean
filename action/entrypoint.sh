#!/usr/bin/env bash
# Container entry point for the RosettaLean action (static + attribution only).
set -uo pipefail

export REPORT_DIR="${REPORT_DIR:-${GITHUB_WORKSPACE:-/github/workspace}/.rosettalean/reports}"
mkdir -p "$REPORT_DIR"
export PYTHONPATH="/opt/rosettalean/action/scripts:${PYTHONPATH:-}"

if [ "${IS_PR:-false}" = true ]; then
  : "${BASE_SHA:?Set BASE_SHA for PR checks}" "${HEAD_SHA:?Set HEAD_SHA for PR checks}"
  git diff --no-color --no-ext-diff --find-renames "$BASE_SHA...$HEAD_SHA" > "$REPORT_DIR/change.diff" || exit 1
  git diff --name-only --find-renames "$BASE_SHA...$HEAD_SHA" > "$REPORT_DIR/changed-files.txt" || exit 1
fi
static_status=0
python /opt/rosettalean/action/scripts/static_admission.py || static_status=$?

attribution_status=0
python /opt/rosettalean/action/scripts/attribution.py || attribution_status=$?

# Static-only runs must never inherit a stale kernel result from the workspace.
printf '%s\n' '{"skipped":true,"reason":"static container does not execute Lean"}' > "$REPORT_DIR/kernel.json" || exit 1
python /opt/rosettalean/action/scripts/combine.py || exit 1

if [ "$static_status" -ne 0 ]; then
  echo "static admission rejected the change"
fi
if [ "$attribution_status" -ne 0 ]; then
  echo "attribution verification failed"
fi

if [ "$static_status" -ne 0 ] || [ "$attribution_status" -ne 0 ]; then
  exit 1
fi
exit 0
