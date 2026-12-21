#!/usr/bin/env bash
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp spec/rosettalean.example.toml "$work/rosettalean.toml"
cp lean_meta/lean-toolchain "$work/"
printf 'name = "smoke"\n' > "$work/lakefile.toml"
mkdir "$work/Local"
printf 'theorem helper : True := by trivial\n' > "$work/Local/Helper.lean"
printf 'import Local.Helper\ntheorem smoke : True := helper\n' > "$work/Smoke.lean"
# The Action writes reports as the runner. The verifier reads as UID 1000.
chmod 755 "$work"
docker run --rm --user "$(id -u):$(id -g)" --network=none -v "$work:/github/workspace" rosettalean/action:0.1.0
python - "$work/.rosettalean/reports/admission.json" <<'PY'
import json, sys
with open(sys.argv[1]) as report:
    result = json.load(report)
assert result["ok"] and result["stages"]["kernel_check"]["status"] == "skipped", result
PY
cd "$work"
rosettalean-verify verify --backend docker --root . --config rosettalean.toml --json Smoke.lean > result.json || { cat result.json; exit 1; }
python - <<'PY'
import json
with open("result.json") as report:
    result = json.load(report)
assert result["ok"] and result["network_enforced"] and not result["sorry_warnings"], result
PY
