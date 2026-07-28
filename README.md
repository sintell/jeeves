# Jeeves

Jeeves is Python CLI for running autonomous development loop against Markdown
issues with [`opencode`](https://opencode.ai/).

Common workflow:

1. Keep backlog as Markdown issues with acceptance criteria.
2. Write one instruction file that tells agent how to handle each issue.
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
./jeeves.py backlog.md instructions.md
./jeeves.py --issues-file backlog.md instructions.md
```

Issue directory:

```sh
./jeeves.py --issues-dir docs/issues instructions.md
```

Remote providers:

```sh
./jeeves.py --github-repo owner/repo --github-label ready instructions.md
./jeeves.py --forgejo-base-url https://forgejo.example.com --forgejo-repo owner/repo --forgejo-label ready instructions.md
./jeeves.py --jira-base-url https://jira.example.com --jira-jql "project = APP" --jira-label ready instructions.md
```

Remote provider flags configure issue selection and label lifecycle only. They do
not imply editing remote issue bodies.

Provider notes:

- Local Markdown provider uses real issue file as source of truth and editable workfile.
- GitHub requires `--github-repo`, uses repeatable `--github-label` with all-label semantics, claims with `--github-claim-label` (default `jeeves/in-progress`), marks done with `--github-done-label` (default `jeeves/done`), and reads token from `GITHUB_TOKEN` by default.
- Forgejo requires `--forgejo-base-url` plus `--forgejo-repo`, uses repeatable `--forgejo-label` with all-label semantics, claims with `--forgejo-claim-label` (default `jeeves/in-progress`), marks done with `--forgejo-done-label` (default `jeeves/done`), and reads token from `FORGEJO_TOKEN` by default.
- JIRA requires `--jira-base-url` plus `--jira-jql`, uses repeatable `--jira-label` with all-label semantics, claims with `--jira-claim-label` (default `jeeves-in-progress`), marks done with `--jira-done-label` (default `jeeves-done`), and reads auth from `JIRA_BEARER_TOKEN` or from `JIRA_EMAIL` plus `JIRA_TOKEN` by default.
- Remote providers are read-only except label updates. Jeeves never edits remote body, comments, description, status, assignees, transitions, or similar fields.
- GitHub and Forgejo skip pull requests. All remote providers skip issues already carrying claim or done label.
- If selected issue has no parseable acceptance criteria, Jeeves synthesizes local `Acceptance criteria` in workfile so loop still has checklist. Remote source ticket stays unchanged.
- GitHub, Forgejo, and JIRA use provider-backed workfiles under `.jeeves/github-issues/...`, `.jeeves/forgejo-issues/...`, and `.jeeves/jira-issues/...`. `--dry-run` prints planned `Workfile:` path, and TUI task details show same path.
- Label lifecycle: success removes claim label and adds done label; failure or interruption leaves claim label in place; `--dry-run` never mutates labels; `--resume` continues from recorded provider-backed workfile and existing claim only when remote state still matches safe resume checks.
Common options:

- `--model MODEL` to choose opencode model.
- `--github-*`, `--forgejo-*`, and `--jira-*` to configure one remote issue provider.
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

## Instruction File

Instruction file tells opencode how to handle selected issue. This repo ships
`instructions.md` as working example: inspect code, update action plan, make
change, run quality gates, update results, and commit finished work.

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
