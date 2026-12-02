# RosettaLean GitHub Action

One-line admission for downstream zero-server mathematics repositories.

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
      - uses: rosettalean/rosettalean/action@v1
        with:
          config: rosettalean.toml
          sandbox: docker
```

## What it does, in order

| Step | Script | Guarantee |
| --- | --- | --- |
| Static admission | `scripts/static_admission.py` | no `sorry`/`axiom`/`#eval`/`IO.`/elaborator constructs, no protected-file edits, theorem statements unchanged, paired `.md` present and consistent |
| Kernel check | `scripts/kernel_check.py` | the changed modules compile with `lake env lean` inside `--network=none`, read-only mounts and rlimits |
| Attribution | `scripts/attribution.py` | Proof DAG extraction, contributor scoring, preview comment; optionally fails when the committed contributor block is stale |
| Preview comment | `scripts/comment.py` | posts/updates the attribution table on the PR (best-effort by default) |
| Combine | `scripts/combine.py` | `admission.json` artifact with per-stage status |

## Inputs

| Input | Default | Notes |
| --- | --- | --- |
| `token` | `github.token` | needs `pull-requests: write` for the comment |
| `config` | `rosettalean.toml` | manifest path |
| `base-sha` / `head-sha` | PR event SHAs | statement pinning range |
| `setup-toolchain` | `true` | installs elan from `lean-toolchain` when `lake` is missing |
| `mathlib-cache` | `true` | caches `.lake` + `elan`; runs `lake exe cache get` on a miss |
| `sandbox` | `docker` | `docker` (isolated, required), `local` (explicit downgrade), `auto` |
| `allow-local-sandbox` | `false` | must be `true` to accept the non-isolated backend |
| `build-image` / `image` | `true` / `rosettalean/verifier:0.1.0` | sandbox image |
| `attribution-comment` / `attribution-comment-mode` | `true` / `best-effort` | PR comment behaviour |
| `verify-attribution` | `false` | fail when the committed contributor block is stale |
| `report-dir` | `.rosettalean/reports` | artifact directory |

## Container variant

```bash
docker build -f action/Dockerfile -t rosettalean/action:0.1.0 .
docker run --rm -e GITHUB_WORKSPACE=/github/workspace -v "$PWD:/github/workspace" rosettalean/action:0.1.0
```

The container variant runs the static, pair and attribution stages only. Use the
composite action with `sandbox: docker` when the kernel check must run in the
network-denied container.

## Security notes

* The sandbox image is built from `verifier/Dockerfile`; it pins elan + the
  toolchain and mounts the checkout read-only.
* The token is only used for reading issue/PR data and posting one comment. It is
  never passed to the sandbox container, which receives no secrets.
* `sandbox: local` is a development affordance. The report records
  `network_enforced: false` and maintainers should treat it as such.
