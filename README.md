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
./jeeves.py --config jeeves.json --provider jira-ready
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
  }
}
```

Provider config controls issue selection, optional final result publication,
and remote label lifecycle. It does not imply editing remote issue bodies.

Provider notes:

- Local Markdown provider uses real issue file as source of truth and editable workfile, plus optional `publish_result` to refresh harness-managed `Results` block.
- GitHub provider config uses `repo`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, optional `token_env`, and optional `api_base_url`.
- Forgejo provider config uses `base_url`, `repo`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, and optional `token_env`.
- JIRA provider config uses `base_url`, `jql`, optional `eligibility_labels`, optional `claim_label`/`done_label`, optional `publish_result`, and auth env names such as `bearer_token_env`, `username_env`, and `token_env`.
- `publish_result` stays off by default. When enabled, local providers update one managed `Results` block, and GitHub, Forgejo, and JIRA post one idempotent completion comment after review succeeds.
- Remote providers are read-only except completion comments and claim/done label updates. Jeeves never edits remote body, description, status, assignees, transitions, or similar fields.
- GitHub and Forgejo skip pull requests. All remote providers skip issues already carrying claim or done label.
- If selected issue has no parseable acceptance criteria, Jeeves synthesizes local `Acceptance criteria` in workfile so loop still has checklist. Remote source ticket stays unchanged.
- GitHub, Forgejo, and JIRA use provider-backed workfiles under `.jeeves/github-issues/...`, `.jeeves/forgejo-issues/...`, and `.jeeves/jira-issues/...`. `--dry-run` prints planned `Workfile:` path, and TUI task details show same path.
- Label lifecycle: success removes claim label and adds done label; failure or interruption leaves claim label in place; `--dry-run` never mutates labels; `--resume` continues from recorded provider-backed workfile and existing claim only when remote state still matches safe resume checks.
Common options:

- `--model MODEL` to choose opencode model.
- `--config PATH --provider NAME` to select one named provider definition.
- `--quality-gate COMMAND` to run repo-owned checks before review.
- `--dry-run` to preview selected issue and stage order without editing files.
- `--tui` or `--no-tui` to force interactive or plain output.
- `--worktree-dir PATH` to run each issue in isolated git worktree.

Use `./jeeves.py --help` for full option reference.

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
criteria to issue file before work starts.

## Built-In Instructions

Jeeves ships its default task-handling instructions in code via
`jeeves_core.instructions.DEFAULT_INSTRUCTIONS`.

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
