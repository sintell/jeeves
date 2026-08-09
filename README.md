# Jeeves

Jeeves is Python CLI for running autonomous development loop against Markdown
issues with [`opencode`](https://opencode.ai/).

Common workflow:

1. Keep backlog as Markdown issues with acceptance criteria.
2. Use Jeeves built-in task instructions.
3. Run Jeeves inside target git repo.
4. Let Jeeves pick next actionable issue, implement it, run review pass, then
   wait for more work.

## Requirements

- Python 3.10 or newer.
- `opencode` installed and on `PATH`.
- Git repository for project you want Jeeves to work in.

## Setup

Install project dependencies:

```sh
poetry install
```

Jeeves uses `textual` for interactive TUI, so `poetry install` is enough for
both normal and TUI runs.

## Run Jeeves

Run from inside git repo you want Jeeves to operate on.

Local Markdown issues are default and simplest path.

Single issue file:

```sh
./jeeves.py backlog.md
./jeeves.py --issues-file backlog.md
```

Issue directory:

```sh
./jeeves.py --issues-dir docs/issues
```

Named providers from `jeeves.json`:

```sh
./jeeves.py --config jeeves.json --provider local-docs
./jeeves.py --config jeeves.json --provider github-ready
./jeeves.py --config jeeves.json --provider forgejo-ready
./jeeves.py --config jeeves.json --provider jira-ready --pr-provider github-prs
```

Example config:

```json
{
  "providers": {
    "local-docs": {
      "kind": "local_dir",
      "issues_dir": "docs/issues",
      "publish_result": true
    },
    "github-ready": {
      "kind": "github",
      "repo": "owner/repo",
      "eligibility_labels": ["ready"],
      "publish_result": true,
      "token_env": "GITHUB_TOKEN"
    },
    "forgejo-ready": {
      "kind": "forgejo",
      "base_url": "https://forgejo.example.com",
      "repo": "owner/repo",
      "eligibility_labels": ["ready"],
      "publish_result": true,
      "token_env": "FORGEJO_TOKEN"
    },
    "jira-ready": {
      "kind": "jira",
      "base_url": "https://jira.example.com",
      "jql": "project = APP",
      "eligibility_labels": ["ready"],
      "publish_result": true,
      "bearer_token_env": "JIRA_BEARER_TOKEN"
    }
  },
  "pull_request_providers": {
    "github-prs": {
      "kind": "github",
      "repo": "owner/repo",
      "base_branch": "main",
      "token_env": "GITHUB_TOKEN"
    },
    "forgejo-prs": {
      "kind": "forgejo",
      "base_url": "https://forgejo.example.com",
      "repo": "owner/repo",
      "base_branch": "main",
      "token_env": "FORGEJO_TOKEN"
    }
  }
}
```

Provider config controls issue selection, optional final result publication,
and remote label lifecycle. It does not imply editing remote issue bodies.
Pull request provider config is separate and optional. Normal issue loop never
creates PRs automatically.

Provider notes:

- Local Markdown provider uses real issue file as bootstrap input plus editable history surface, with optional `publish_result` to refresh harness-managed `Results` block.
- GitHub provider config uses `repo`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, optional `token_env`, and optional `api_base_url`.
- Forgejo provider config uses `base_url`, `repo`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, and optional `token_env`.
- JIRA provider config uses `base_url`, `jql`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, and auth env names such as `bearer_token_env`, `username_env`, and `token_env`.
- `publish_result` stays off by default. When enabled, local providers update one managed `Results` block, and GitHub, Forgejo, and JIRA post one idempotent completion comment after review succeeds.
- Remote providers are read-only except completion comments and claim/done label updates. Jeeves never edits remote body, description, status, assignees, transitions, or similar fields.
- GitHub and Forgejo skip pull requests. All remote providers skip issues already carrying claim or done label.
- If selected issue has no parseable acceptance criteria, Jeeves synthesizes local `Acceptance criteria` in workfile during bootstrap so loop still has checklist. Remote source ticket stays unchanged.
- GitHub, Forgejo, and JIRA use provider-backed workfiles under `.jeeves/github-issues/...`, `.jeeves/forgejo-issues/...`, and `.jeeves/jira-issues/...`. `--dry-run` prints planned `Workfile:` path, and TUI task details show same path.
- Label lifecycle: success removes claim label and adds done label; failure or interruption leaves claim label in place; `--dry-run` never mutates labels; `--resume` continues from recorded provider-backed workfile and existing claim only when remote state still matches safe resume checks.
Common options:

- `--model MODEL` to choose opencode model.
- `--config PATH --provider NAME` to select one named provider definition.
- `--config PATH --provider NAME --pr-provider NAME` to also select independent pull request destination config.
- `--max-issue-cycles N` to cap full implementation/review passes for one issue. First pass is cycle `1`.
- `--no-planning` to skip the planning stage and start each issue at implementation. Jeeves now refuses large risky issues in this mode unless you also pass `--allow-large-no-planning`.
- Recommended token-safer shape for bigger work: leave planning enabled and run repo checks with `./jeeves.py --issues-file docs/issues/... --quality-gate "poetry run ruff check ." --quality-gate "poetry run mypy" --quality-gate "poetry run pytest"`.
- `--quality-gate COMMAND` to run repo-owned checks before review.
- `--dry-run` to preview selected issue and stage order without editing files.
- Failed or interrupted live runs keep manifest, timeline, log, and stage artifacts under `.jeeves/runs/` for inspection and resume.
- `--keep-temp` also preserves successful fresh-run artifact directories instead of cleaning them up after completion.
- `--tui` or `--no-tui` to force interactive or plain output.
- `--worktree-dir PATH` to run each issue in isolated git worktree.

Use `./jeeves.py --help` for full option reference.

## Acceptance State And Cycles

Jeeves now treats acceptance criteria as harness-owned runtime state after one
bootstrap read from issue text.

- At issue start, Jeeves parses `Acceptance criteria` from selected issue or synthesizes them once when missing.
- After that bootstrap, authoritative checklist lives in Jeeves manifest state, not in provider-backed workfile markdown or remote issue body.
- Implementation and review stages should read and update acceptance through Jeeves-provided MCP tools such as `acceptance_list`, `acceptance_summary`, `acceptance_complete`, and `acceptance_add`.
- Workfile markdown still matters for human-readable plan and results history, but checkbox edits after run start do not replace persisted acceptance state.
- `--resume` continues from persisted harness state for acceptance and cycle counts; it does not re-bootstrap from latest provider/body/workfile markdown.

After each review, Jeeves checks persisted acceptance state.

- If no criteria remain open, issue finishes normally.
- If criteria remain open, Jeeves automatically starts another implementation/review cycle for same issue.
- `--max-issue-cycles` limits those full passes per issue. First implementation/review pass counts as cycle `1`.
- If cap is reached and criteria still remain open, Jeeves stops with error and leaves issue unfinished. It does not mark issue done or publish successful completion for that issue.

Jeeves injects its acceptance MCP server through per-run inline
`OPENCODE_CONFIG_CONTENT` instead of relying on repo-installed custom tools or
OpenCode-managed local MCP processes.

- Inline injection keeps setup repo-agnostic for local and remote providers.
- Remote HTTP MCP keeps server owned by Jeeves, which makes per-run lifecycle and resume behavior predictable.
- Injected config stays narrowly scoped to Jeeves-owned runtime overrides instead of requiring persistent `opencode.json` edits.
- This MCP integration currently covers acceptance-state management only. Broader harness-via-tools migration is future work.

## Issue Format

Jeeves looks for headings starting with `# Issue ` or `## Issue ` and selects
first issue with unchecked acceptance criteria when either:

- issue status is not terminal, or
- issue status is terminal but at least one unchecked criterion is marked
  `[Review note]`.

Minimal shape:

```md
# Issue 1: Add health check endpoint

- **Status**: Open
- **Action plan**:
- **Results**:
- **Acceptance criteria**:
  - [ ] Application exposes `GET /health`.
  - [ ] Endpoint returns `200` with small JSON payload.
```

Contributor workflow in this repo uses one issue per file under `docs/issues/`.
If local issue lacks parseable acceptance criteria, Jeeves adds synthetic local
criteria to issue file before work starts, then tracks completion in harness
state for rest of run.

## Built-In Instructions

Jeeves ships its default task-handling instructions in code via
`jeeves_core.core.instructions.DEFAULT_INSTRUCTIONS`.

## Development

Install dependencies:

```sh
poetry install
```

Common quality gates:

```sh
poetry run pytest
poetry run ruff check .
poetry run mypy
poetry run python jeeves.py --help
```

## More Detail

Main README keeps common path only. For implementation history and deeper
behavior around locking, resume, TUI work, artifacts, and other runtime details,
see `docs/issues/` and command help:

```sh
./jeeves.py --help
```
