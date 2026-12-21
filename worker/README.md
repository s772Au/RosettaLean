# worker

`rosettalean-cli` — the volunteer edge client. It runs on a contributor's machine,
uses only local credentials, and coordinates with the repository exclusively through
Git + the GitHub API.

```bash
rosettalean-cli init --token "$GH_TOKEN" --login alice \
    --owner OpenPolymath --repo openpolymath \
    --base-url http://localhost:11434/v1 --model qwen2.5-coder:14b
rosettalean-cli status --limit 5
rosettalean-cli run --issue 42 --dry-run
rosettalean-cli run --issue 42
```

## Configuration (local only)

Search order: `--config` → `ROSETTALEAN_WORKER_CONFIG` → `./.rosettalean/worker.toml`
→ `%APPDATA%/rosettalean/worker.toml` (Windows) or `~/.config/rosettalean/worker.toml`.
The worker creates the file with owner-only access (POSIX 0600 or a Windows user ACL). The file is local and is git-ignored by the repository
template. `WorkerConfig.redacted()` is the only representation that may be printed or
logged; the raw token is never rendered.

Environment overrides exist for CI/containers: `ROSETTALEAN_GITHUB_TOKEN`,
`ROSETTALEAN_GITHUB_API`, `ROSETTALEAN_LOGIN`, `ROSETTALEAN_FORK_OWNER`,
`ROSETTALEAN_REPO_OWNER/NAME/CLONE_URL`, `ROSETTALEAN_TRANSLATOR_BASE_URL`,
`ROSETTALEAN_API_KEY`, `ROSETTALEAN_REASONING_MODEL`, `ROSETTALEAN_EXECUTION_MODEL`,
`ROSETTALEAN_INDEX`, `ROSETTALEAN_IDENTITY_NAME/EMAIL`.

## The run (one issue)

1. **Select** open issues with the `status:open` label, excluding `claimed`, and
   require valid task metadata. Two transports are accepted: the machine-readable
   `<!-- rosettalean:meta -->` YAML block and the standard GitHub Issue Form
   Markdown (`### Field` followed by the value), so humans creating an issue from
   the web template produce a task the worker can pick up.
2. **Claim** (`claims.py`): post `/claim <worker-id>`; poll until a referee-bot
   `/claimed-by @<login> until <ISO8601>` lease confirms ownership, or until the
   deterministic first-come rule confirms it. A worker never starts inference
   before the lock is confirmed. Losing returns `claim_lost` and exits quietly.
   Claims older than the lease TTL are ignored (no dead-worker deadlock), releases
   are ordered by `(comment timestamp, comment id)` so a same-second `/release`
   still revokes the claim, and `renew()` posts `/renew` only (never a duplicate
   `/claim`). A worker waits one polling period for a configured referee bot
   before falling back to first-come.
3. **Clone** the upstream repository anonymously into a temporary workspace; create
   the branch `rosettalean/issue-<n>-<worker-id>`.
4. **Generate** with the translator pipeline: retrieval alignment, reasoning plan,
   execution model, local checks, kernel-backed repair loop.
5. **Commit** the proof locally so git blame can attribute the new declarations to
   the worker identity.
6. **Extract** the Proof DAG (Lean backend if available, else source heuristic),
   write `dag/<domain>/<name>.json`.
7. **Attribute**: blame the project layer at HEAD, score, render the paired narrative
   and write the frontmatter with the generated contributor block.
8. **Verify locally**: the whole admission pipeline (preflight, path policy,
   statement pinning, kernel check through `lake`/Docker, pair conformance) must
   pass. No verification, no PR.
9. **Publish** through the Git Data API as **one commit** (blobs → tree → commit →
   ref), falling back to per-file Contents-API commits if the API rejects the
   single-commit path. The fork is created asynchronously (202), so the worker polls
   until it is readable before pushing. Then it opens the PR (`Closes #<issue>`,
   trajectory summary, attribution preview) and comments `/done <pr>`.
10. **Fail soft**: on any failure the worker comments why and posts `/release`, so
    the issue never stays locked by a worker that gave up.

## Commands

| Command | Purpose |
| --- | --- |
| `init` | write a validated local configuration |
| `run` | claim, generate, verify locally, publish (`--dry-run` skips publishing) |
| `verify-local` | run the admission pipeline on a local checkout/diff |
| `translate` | NL → Lean locally without publishing |
| `status` | print the redacted config and candidate issues |

## Security notes

* the PAT is used for API calls only; the sandbox container never receives it;
* loopback endpoints (local Ollama, mock servers) bypass any system HTTP proxy, so
  `HTTP_PROXY` cannot break local inference or tests;
* the repository is cloned read-only/anonymously and nothing is pushed via git
  credentials (Git Data API for one-commit publishing, Contents API fallback);
* the worker refuses to publish anything its local admission pipeline rejected;
* workspace directories are removed after each run.

## Contract v1.1 changes

* The worker ClaimCoordinator only accepts /claimed-by leases from
  [claims].trusted_claim_bots (default github-actions[bot]); forged leases from ordinary
  accounts are ignored, including for the bot-grace wait.
* Deterministic /release clears a claim only when the release author is the claim author.
* GitHub issue and comment listings paginate to the last page, so active-claim caps and the
  newest lease are computed over the complete timeline.
* The worker passes require_kernel_types whenever the verifier compiler is the network-denied
  DockerSandbox, so semantic kernel types are part of the local admission gate.

## Round-3 runtime close-out

* The issue-form parser maps Human source to source_ref.
* The worker extraction path can rely on the verifier image's baked
  /opt/rosettalean_meta library when the worker host has no lake; the mounted
  /deps/lean_meta path is an optional override.
