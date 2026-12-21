# RosettaLean GitHub Action

Contract v1.1 reusable composite action for downstream zero-server mathematics
repositories. It exposes four fail-closed modes behind one entry point:

| Mode | Trigger | What it does |
| --- | --- | --- |
| `verify` (default) | `pull_request` | static admission → pinned toolchain + Mathlib cache → network-denied kernel check → Proof DAG, attribution and RSI gates → preview comment → combined report |
| `claim` | `issue_comment` | referee bot for `/claim <worker-id>` and `/release <worker-id>`: one lease per issue, claim limit enforcement, lease comments |
| `claim-gc` | `schedule` / `workflow_dispatch` | expire stale or malformed referee leases, remove the claimed label |
| `attribution-sync` | `push` to the default branch | rewrite verified pair frontmatter contributors, regenerate `AUTHORS.md` and the aggregated `sbom.json`; never commits or pushes |

Any other value for `mode`, `sandbox` or `allow-local` aborts in the
"Validate inputs" step before a stage runs.

## Verify mode

```yaml
name: Formalization admission
on: pull_request
jobs:
  rosettalean:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: s772Au/RosettaLean/action@<reviewed-40-character-commit-sha>
        with:
          mode: verify
          config: rosettalean.toml
          sandbox: docker
```

Stages, in order: `static_admission.py`, pinned-toolchain install, Lake cache,
sandbox image build, `kernel_check.py`, `attribution.py` (DAG, contributor
scoring and the RSI integrity gates), `comment.py`, `combine.py`,
`summarize.py`.

The sandbox image tag is content-addressed on the pinned toolchain:
`resolve_sandbox_image.py` reads `lean-toolchain` (falling back to
`[lean].toolchain` in the manifest), hashes it and derives
`<image-repository>:<first-12-sha256>`. The build step passes
`--build-arg LEAN_TOOLCHAIN=<toolchain>`, and the Lake `actions/cache` key
includes the same toolchain hash, so a toolchain bump invalidates both the image
and the cache.

The `attribution.py` report now contains an `rsi` stage with the four
`[rsi]` gates (`compression_gain`, `cross_branch_bridge`,
`human_anchor_distance`, `trivial_identity`). A gate violation fails the
verify job; an unevaluable compression gate (no verified base pair / base DAG)
is recorded as `skipped`, never as a failure.

## Claim mode (referee bot)

```yaml
name: Claim referee
on:
  issue_comment:
    types: [created]
permissions:
  issues: write
jobs:
  referee:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: s772Au/RosettaLean/action@<reviewed-40-character-commit-sha>
        with:
          mode: claim
          token: ${{ github.token }}
```

The step runs `action/scripts/claim.py` with these environment variables:
`GITHUB_TOKEN`, `GITHUB_REPOSITORY`, `ISSUE_NUMBER`, `COMMENT_BODY`,
`COMMENT_AUTHOR`, `CONFIG`, and `GITHUB_API_URL` (defaults to
`https://api.github.com`; GitHub Enterprise Server sets it automatically).

* `/claim <worker-id>` adds the `[collaboration].claim_label` label and posts
  `/claimed-by @<login> until <ISO-8601 UTC>` with a
  `[claims].ttl_hours` lease.
* A claimant that already holds `[claims].max_active_claims_per_user`
  unexpired leases (counted across every open claimed issue) is refused: a
  refusal comment is posted, no label is added, and the step exits non-zero.
* An issue already leased to another login is refused the same way.
* `/release <worker-id>` only succeeds for the current lease holder: it
  removes the label and posts a closing `/release` comment that also carries a
  past lease timestamp (so the worker's deterministic fallback also sees the
  release).
* Repeated webhook deliveries are idempotent; ordinary issue chatter is ignored
  (exit 0) so unrelated comments do not fail the workflow.

The step writes `claim.json` into `report-dir`.

## Claim GC mode

```yaml
name: Expire stale claims
on:
  schedule:
    - cron: "17 * * * *"
permissions:
  issues: write
jobs:
  gc:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: s772Au/RosettaLean/action@<reviewed-40-character-commit-sha>
        with:
          mode: claim-gc
```

`action/scripts/claim_gc.py` scans open issues carrying the claimed label,
takes the newest `/claimed-by` comment as the lease, and expires it when the
`until` instant has passed, when the comment is older than `[claims].ttl_hours`,
or when the lease is malformed and older than the TTL. Expiry removes the label
and posts a `/release` comment with the reason; valid leases are left alone.
The step writes `claim-gc.json` with `checked` / `expired` / `kept` counts.

Environment: `GITHUB_TOKEN`, `GITHUB_REPOSITORY`, `GITHUB_API_URL`,
`CONFIG`, `REPORT_DIR`.

## Attribution sync mode

```yaml
name: Attribution sync
on:
  push:
    branches: [main]
permissions:
  contents: write
jobs:
  sync:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0            # git blame needs the full history
      - uses: s772Au/RosettaLean/action@<reviewed-40-character-commit-sha>
        with:
          mode: attribution-sync
          base-ref: ${{ github.event.before }}
          head-ref: ${{ github.sha }}
      - name: Commit regenerated attribution
        run: |
          git add AUTHORS.md theorems
          git diff --cached --quiet || git commit -m "chore: sync attribution"
          git push
```

`action/scripts/attribution_sync.py` runs with `GITHUB_WORKSPACE`,
`BASE_SHA`, `HEAD_SHA`, `CONFIG` and `WORKFLOW`
(`github.event_name`, for the report). For every changed `.lean` file at HEAD
whose paired narrative is `verified` it extracts the Proof DAG (Lean backend
when available, source heuristic fallback), attributes it with git blame,
rewrites the frontmatter `contributors` (descending score) with
`joint_attribution` as the final key, then regenerates:

* `AUTHORS.md` — every pair's contributors aggregated by summed score, with the
  joint attribution as the final line;
* `sbom.json` — the aggregated infrastructure nodes (`name`, `module`,
  `kind`) of the processed DAGs;
* `attribution-sync.json` — the machine-readable report (`checked`,
  `synced`, per-pair results, warnings, errors).

The script never runs `git commit` or `git push`; the workflow commits the
regenerated artifacts so CI owns the audit trail.

## Summary step

`summarize.py` always runs last, even after a failing stage. It reads only the
reports its mode requires and fails closed when one is missing:

| Mode | Required reports | `checked` counts |
| --- | --- | --- |
| verify | `static-admission.json`, `kernel.json`, `attribution.json` | changed files checked by the static stages |
| claim | `claim.json` | issues whose comment timeline was inspected |
| claim-gc | `claim-gc.json` | claimed issues scanned |
| attribution-sync | `attribution-sync.json` | changed Lean files examined |

It emits the four stable outputs and a job summary:

* `verdict` — `pass` or `fail` (an `ok: false` attribution report, including
  an RSI gate violation, fails verify mode);
* `checked` — number of files/issues checked;
* `sorry-count` — kernel sorry warnings plus preflight `sorry` violations;
* `changed-paths` — JSON list of the changed files.

## Inputs

| Input | Default | Notes |
| --- | --- | --- |
| `token` | `github.token` | needs `issues: write` for claim modes and `pull-requests: write` for the verify comment |
| `mode` | `verify` | `verify` \| `claim` \| `claim-gc` \| `attribution-sync`; anything else fails closed |
| `config` | `rosettalean.toml` | manifest path |
| `base-sha` / `head-sha` | PR event SHAs | statement pinning range |
| `base-ref` / `head-ref` | `github.event.before` / `github.sha` | attribution-sync changed-file range |
| `setup-toolchain` | `true` | installs elan from `lean-toolchain` when `lake` is missing |
| `mathlib-cache` | `true` | caches `.lake` + `elan`; runs `lake exe cache get` on a miss |
| `extractor-backend` | `auto` | Lean DAG/tree extraction inside the Docker sandbox; `source` keeps the textual fallback and never runs host `lake` |
| `sandbox` | `docker` | `docker` (isolated, required), `auto`, `local`; any other value fails closed |
| `allow-local` | `false` | must be `true` to accept the non-isolated backend (the legacy `allow-local-sandbox` input was replaced by this name in contract v1.0) |
| `build-image` / `image` | `true` / `rosettalean/verifier:0.1.0` | the image tag is replaced by the toolchain hash |
| `attribution-comment` / `attribution-comment-mode` | `true` / `best-effort` | PR comment behaviour |
| `verify-attribution` | `false` | fail when the committed contributor block is stale |
| `report-dir` | `.rosettalean/reports` | artifact directory |

## Outputs

| Output | Source |
| --- | --- |
| `report` | combined admission report (verify) |
| `attribution` | attribution JSON report (verify) |
| `contributor-block` | rendered contributor block (verify) |
| `verdict` | `steps.summarize.outputs.verdict` |
| `checked` | `steps.summarize.outputs.checked` |
| `sorry-count` | `steps.summarize.outputs.sorry-count` |
| `changed-paths` | `steps.summarize.outputs.changed-paths` |

## Step ids

`validate`, `diff`, `sandbox_image`, `lake-cache`, `kernel`,
`attribution`, `combine`, `claim`, `claim_gc`, `attribution_sync`,
`summarize`.

## Container variant

```bash
docker build -f action/Dockerfile -t rosettalean/action:0.1.0 .
docker run --rm --user "$(id -u):$(id -g)" -e GITHUB_WORKSPACE=/github/workspace -v "$PWD:/github/workspace" rosettalean/action:0.1.0
```

Set `IS_PR=true`, `BASE_SHA` and `HEAD_SHA` with both commits present to check a PR.
The container variant runs the static, pair and attribution stages only. Use the
composite action with `sandbox: docker` when the kernel check must run in the
network-denied container.

## Security notes

* The sandbox image is built from `verifier/Dockerfile`; it pins elan + the
  toolchain and mounts the checkout read-only.
* The token is only used for reading issue/PR data and posting referee/comment
  messages. It is never passed to the sandbox container, which receives no
  secrets.
* Claim mutations never retry (a duplicated lease comment would corrupt the lock
  timeline); the bot re-reads the timeline before granting, so two workers can
  never hold leases at once.
* `sandbox: local` is a development affordance. The report records
  `network_enforced: false` and maintainers should treat it as such.
* Attribution sync regenerates committed artifacts; review the resulting diff
  before pushing (the workflow must not be granted push rights it does not need).

## Round-3 runtime close-out

* The Docker image is built with the repository root as context:
  `docker build -f verifier/Dockerfile -t rosettalean/verifier:0.1.0 .`
  so lean_meta/ can be copied and prebuilt into the image.
* Host elan installation downloads the pinned v4.5.0 elan-init.sh and verifies its
  SHA256 (sha256sum or shasum fallback), matching verifier/Dockerfile.
* After the Lake cache restore and lake exe cache get, a dedicated step runs
  chmod -R a+rX .lake so UID 1000 can read all cached oleans.
* Attribution receives PR_BODY, PR_NUMBER, REPOSITORY, TOKEN, GITHUB_API_URL and
  VERIFY_ATTRIBUTION; linked Closes/Fixes/Resolves issue labels are read through the
  read-only API and joined into the RSI label scope.
* RSI default labels are task:conjecture-rsi and task:refactor-compress.

## Round-4 final close-out

* Closing a [Prove-Sorry] task now works: the base signature may contain sorry
  for the kernel-type probe, while the head is still rejected by static
  admission and the axiom audit if sorry remains.
* Companion .md documentation errors no longer trip the Lean preflight scanner;
  protected-path checks still run for every file type.
