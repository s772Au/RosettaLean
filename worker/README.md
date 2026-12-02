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
The file is written with owner-only permissions and is git-ignored by the repository
template. `WorkerConfig.redacted()` is the only representation that may be printed or
logged; the raw token is never rendered.

Environment overrides exist for CI/containers: `ROSETTALEAN_GITHUB_TOKEN`,
`ROSETTALEAN_GITHUB_API`, `ROSETTALEAN_LOGIN`, `ROSETTALEAN_FORK_OWNER`,
`ROSETTALEAN_REPO_OWNER/NAME/CLONE_URL`, `ROSETTALEAN_TRANSLATOR_BASE_URL`,
`ROSETTALEAN_API_KEY`, `ROSETTALEAN_REASONING_MODEL`, `ROSETTALEAN_EXECUTION_MODEL`,
`ROSETTALEAN_INDEX`, `ROSETTALEAN_IDENTITY_NAME/EMAIL`.

## The run (one issue)

1. **Select** open issues with the `status:open` label, excluding `claimed`, and
   require a valid `rosettalean:meta` block.
2. **Claim** (`claims.py`): post `/claim <worker-id>`; poll until a referee-bot
   `/claimed-by @<login> until <ISO8601>` lease confirms ownership, or until the
   deterministic first-come rule confirms it. A worker never starts inference
   before the lock is confirmed. Losing returns `claim_lost` and exits quietly.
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
9. **Publish** through the GitHub Contents API: ensure the fork, create the branch
   from the base SHA, PUT the `.lean`, `.md`, trajectory JSONL and DAG JSON, open the
   PR (`Closes #<issue>`, trajectory summary, attribution preview), then comment
   `/done <pr>`.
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
* the repository is cloned read-only/anonymously and nothing is pushed via git
  credentials (Contents API only);
* the worker refuses to publish anything its local admission pipeline rejected;
* workspace directories are removed after each run.
