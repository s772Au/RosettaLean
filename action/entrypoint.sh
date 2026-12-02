#!/usr/bin/env bash
# Container entry point for the RosettaLean action (static + attribution only).
set -uo pipefail

export REPORT_DIR="${REPORT_DIR:-${GITHUB_WORKSPACE:-/github/workspace}/.rosettalean/reports}"
mkdir -p "$REPORT_DIR"
export PYTHONPATH="/opt/rosettalean/action/scripts:${PYTHONPATH:-}"

static_status=0
python /opt/rosettalean/action/scripts/static_admission.py || static_status=$?

attribution_status=0
python /opt/rosettalean/action/scripts/attribution.py || attribution_status=$?

python /opt/rosettalean/action/scripts/combine.py || true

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
