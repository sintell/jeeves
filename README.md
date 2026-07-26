# Jeeves

Jeeves is a small Python CLI that runs autonomous development iterations with
[`opencode`](https://opencode.ai/). It reads an issues markdown file, selects the
next actionable issue, asks opencode to implement exactly that issue, then runs a
second opencode pass to review the latest commit.

The intended workflow is simple: keep a project backlog in markdown, describe how
tasks should be handled in an instruction file, and let Jeeves keep processing
actionable issues until none remain or you stop it.

## Features

- Selects the next issue with open acceptance criteria.
- Skips issues with terminal statuses such as `Closed`, `Superseded`, `Rejected`,
  `Won't do`, or `Done`.
- Passes project-specific task instructions to opencode.
- Streams opencode progress while preserving full raw JSON output in temp files.
- Logs text, tool use, step boundaries, token usage, and elapsed time to
  `jeeves.log`, with conservative secret redaction applied to normalized log text.
- Writes a redacted `event-timeline.jsonl` artifact for machine-readable run and
  stage diagnostics.
- Stores machine-readable issue identity and status history in `run-manifest.json`
  so runs, resumes, and locks can correlate same Markdown issue safely.
- Runs a review pass against the latest commit after implementation.
- Verifies implementation and review postconditions against git state and issue-file updates.
- Supports review feedback loops by treating unchecked `[Review note]` criteria
  on terminal issues as actionable work.
- Can run each issue in its own optional git worktree to avoid collisions with
  user edits in active worktree.
- Uses per-issue lock files to prevent concurrent Jeeves runs from selecting the
  same task.

## Requirements

- Python 3.10 or newer.
- `opencode` installed and available on `PATH`.
- A git repository for the target project.

Install Jeeves runtime dependencies before use. Jeeves now includes the
`textual` TUI runtime dependency in addition to the Python standard library.

## Usage

Run Jeeves from inside git repository. Harness exits before starting OpenCode if
current working directory is not in repo.

```sh
./jeeves.py --issues-file ISSUES.md instructions.md
./jeeves.py --issues-dir issues/ instructions.md
```

Example:

```sh
./jeeves.py backlog.md instructions.md
```

Arguments:

- `ISSUES.md`: markdown file containing issue sections.
- `instructions.md`: task-handling instructions passed to opencode.

Options:

- `--model MODEL`: opencode model to use. Defaults to `openai/gpt-5.4`.
- `--issues-file ISSUES.md`: read issues from one markdown file. This is the
  same behavior as the positional `ISSUES.md` form.
- `--issues-dir DIR`: read issues from multiple readable files in a directory,
  in sorted filename order. Each selected issue is updated and reviewed in the
  file it came from.
- `--max-stage-tokens N`: stop future stages when one completed stage spends
  more than `N` total tokens.
- `--max-run-tokens N`: stop future stages when accumulated completed-stage
  token usage for run exceeds `N`.
- `--token-price-per-million PRICE`: enable cost calculations using `total_tokens`
  multiplied by `PRICE / 1_000_000`.
- `--max-stage-cost AMOUNT`: stop future stages when one completed stage cost
  exceeds `AMOUNT`. Requires `--token-price-per-million`.
- `--max-run-cost AMOUNT`: stop future stages when accumulated completed-stage
  cost exceeds `AMOUNT`. Requires `--token-price-per-million`.
- `--quality-gate COMMAND`: run harness-owned shell command after implementation
  succeeds and before review begins. Repeat flag for multiple gates.
- `--quality-gates-file PATH`: read one harness-owned quality gate command per
  non-empty line from file. Lines starting with `#` are ignored.
- `--redaction-pattern REGEX`: add extra regex redaction for normalized logs
  and `run-manifest.json`. Repeat flag for multiple project-specific patterns.
- `--tui`: force the interactive Textual TUI with planned task cards, live
  progress/detail pane, and footer metrics.
- `--no-tui`: force plain terminal output.
- Use exactly one of `--issues-file` or `--issues-dir`.
- `--debug`: print parsed opencode event diagnostics while streaming.
- `--keep-temp`: keep temporary opencode output files after the run.
- `--dry-run`: validate configuration and print the first planned issue, stage
  order, artifact destinations, and backend command summary without starting
  OpenCode or modifying files.
- `--dry-run-artifact-dir PATH`: when used with `--dry-run`, print the prompt
  snapshot and raw output paths Jeeves would use under `PATH` without creating
  that directory or any artifact files.
- `--worktree-dir PATH`: create or reuse deterministic per-issue git worktrees
  under `PATH`, then run agent and postconditions there instead of active
  worktree.
- `--cleanup-worktree`: remove isolated worktree after successful run when it is
  clean. Requires `--worktree-dir`.

Example with options:

```sh
./jeeves.py backlog.md instructions.md --model openai/gpt-5.5 --keep-temp
./jeeves.py --issues-dir docs/issues instructions.md --dry-run
./jeeves.py --issues-dir docs/issues instructions.md \
  --dry-run --dry-run-artifact-dir .jeeves-preview
./jeeves.py --issues-dir docs/issues instructions.md \
  --quality-gate "poetry run pytest" \
  --quality-gate "poetry run ruff check ." \
  --quality-gate "poetry run mypy"
./jeeves.py --issues-dir docs/issues instructions.md \
  --worktree-dir .jeeves-worktrees
```

Use worktree mode when long runs may collide with uncommitted user edits,
parallel agents, or branch switching in active checkout. Jeeves keeps isolated
worktrees by default for inspection and resume safety; only `--cleanup-worktree`
removes them, and only after successful clean runs.

Use dry-run mode to inspect what Jeeves would do before enabling agent
execution. Dry run still performs normal preflight validation, including git,
issue-source, instruction-file, and `opencode` availability checks, so invalid
configurations still exit non-zero.

Live runs are long-lived by default. If startup finds no actionable issue, or if
all current actionable issues finish, Jeeves stays alive, polls the configured
issue source once per second, and resumes automatically when new actionable work
appears. Stop that waiting state with normal interruption: `Ctrl+C` in plain
mode or `Ctrl+Q` in the TUI.

Textual TUI example:

```text
Planned Tasks                     Detail & Progress
Issue 45: Integrate TUI runtime   File: docs/issues/045-...md
Task 1 | Iteration 1              Status: IN PROGRESS
IN PROGRESS | Acceptance 5/15     Current stage: implementation

Issue 46: Future task             implementation | backend: Backend started...
Task 2                            implementation | tool: Read (functions.read)
TODO | Acceptance 0/6             implementation | Step finished: plan

Status: running | Tasks: 2 | Total runtime: 00:03:12 | Task runtime: 00:01:08 |
Total tokens: 18432 (i:9011 o:6320 r:2101 c:220/780) |
Task tokens: 9231 (i:4512 o:3110 r:1609 c:120/340)
```

Use `--no-tui` when you want the original plain stdout/stderr stream instead of
the interactive screen, for example in CI logs or when piping output.

## Issue Locking

Jeeves creates one lock file per selected issue under `.jeeves-locks/` in the
repository root. Each lock stores the issue file, issue title, run id, process
id, hostname, start time, and manifest artifact path.

Selection policy:

- A normal run tries to lock each actionable issue in priority order.
- If an issue is already locked, Jeeves skips it and tries the next actionable
  issue.
- If every actionable issue is locked, Jeeves stops with `issue_locked` instead
  of stealing a lock automatically.
- Resume reuses the same run id and may keep working under its own existing lock.

Locks from failed or interrupted runs are left in place so the manifest and lock
metadata can be inspected or resumed safely. Stale lock detection is
conservative: Jeeves may report that the recorded process is gone, the manifest
path is missing, or the recorded run already completed, but it still refuses to
delete or steal that lock automatically.

On normal startup in both plain and TUI mode, Jeeves also attempts automatic
recovery for stale locks that still point at resumable manifests. It processes
stale locks in deterministic lock-path order, rebuilds the recorded command
exactly like explicit `--resume`, and stops on the first manifest that is unsafe
or no longer resumable. TUI startup preloads first recovered task into state and
shows later queued recoveries through planned-task cards while each recovery
runs. This only resumes same-run work and completed-run lock release paths; it
does not delete or rewrite unrelated locks.

Manual recovery:

1. Inspect the lock JSON in `.jeeves-locks/` and the recorded `artifact_path`.
2. Use `poetry run python jeeves.py --resume ...` when you want targeted manual recovery or when `--dry-run` reports a stale lock without auto-resuming it.
3. Only after confirming the lock is stale and not safely resumable, remove the specific lock file manually and rerun Jeeves.

Example quality gate file:

```text
poetry run pytest
poetry run ruff check .
poetry run mypy
```

## Issue Format

Jeeves looks for issue headings that start with `# Issue ` or `## Issue ` and
contain a colon. It selects the first issue that has an unchecked acceptance
criterion.

```md
# Issue 1: Add health check endpoint

- **Status**: Open
- **Action plan**:
- **Results**:
- **Acceptance criteria**:
  - [ ] Application exposes `GET /health`.
  - [ ] Endpoint returns `200` with a small JSON payload.
  - [ ] Tests cover the endpoint.
```

Terminal statuses are skipped unless the issue still has an unchecked acceptance
criterion marked as a review note:

```md
- [ ] [Review note] Fix missing test for error path.
```

This lets the review pass add actionable follow-up work without reopening the
entire original task.

## Instruction File

The instruction file defines how opencode should handle each selected issue. This
repository includes `instructions.md`, which directs opencode to:

- inspect relevant code before editing,
- write an action plan into the selected issue,
- implement the task,
- run appropriate quality gates,
- update results and acceptance criteria,
- commit the completed task,
- emit a final report beginning with `Implemented issue`.

You can customize this file for your own repository conventions.

## Runtime Behavior

For every iteration, Jeeves:

1. Reads the issues file and extracts the next actionable issue.
   Upcoming TUI planned-task list is read-only pre-run snapshot of up to requested
   iteration count. Jeeves still re-reads issue source and selects live next issue
   at execution time, so displayed plan may be reconciled if issue files change.
2. Upcoming TUI planned-task list should exclude issues already locked by other
   runs when same run owner and lock directory are available, but it remains a
   read-only pre-run snapshot that may still reconcile if issue files or locks
   change during execution.
3. If `--dry-run` is set, prints the selected issue, planned stages, optional
   artifact destinations, and backend command summary, then exits without
   starting OpenCode, creating logs, locks, or manifests.
4. Builds a prompt from the instruction file and issue section.
5. Starts one `opencode web --hostname 192.168.50.166 --port 0 --mdns --print-logs` server for live runs and keeps it available while the harness is waiting for more work.
6. Runs prompts with `opencode run --attach` against that server.
7. In plain mode, streams live assistant text to the terminal.
8. In TUI mode, shows a two-column Textual interface with planned task cards on
   the left, live progress or detail view for the selected task on the right,
   and footer metrics for run/task runtime plus token totals. Keybindings:
   `Up`/`Down` move task selection, `Tab` toggles progress vs detail for the
   selected task, and `Ctrl+Q` exits the TUI and interrupts the active backend.
9. `--no-tui` keeps the existing plain stdout/stderr experience, while TUI mode
   still preserves `jeeves.log`, raw output artifacts, prompt snapshots, and
   run-manifest updates.
10. Writes raw opencode output to a temporary file.
11. Requires a final implementation report beginning with `Implemented issue`.
12. Optionally runs harness-owned quality gate commands before review; failed
    gates stop run with `validation_failed` and store stdout/stderr artifacts.
13. Validates implementation postconditions by checking the reported branch and
    commit against repository state in same worktree where agent ran, requiring
    HEAD to match the reported implementation commit, and confirming the selected
    issue section changed.
14. Re-reads the completed issue section.
15. Runs a review prompt against the latest commit on the same server.
16. Requires a final review report beginning with `Reviewed issue`.
17. Validates review postconditions by checking the reviewed commit exists and
    still matches the recorded implementation commit.
18. Records token usage, elapsed time, harness-owned gate results,
     postcondition results, original cwd, execution cwd, worktree branch,
     issue identity, issue status history, optional lock reference, and
     issue-file path handling in `jeeves.log` and `run-manifest.json`.
19. Checks configured token and optional cost budgets before each new stage and
     after each completed stage, then stops with `budget_exceeded` if a limit is
     already breached.

If opencode exits with a non-zero status or does not produce the expected final
report prefix, Jeeves stops with classified errors such as
`backend_start_failed`, `backend_run_failed`, `missing_report`,
`invalid_report`, `validation_failed`, `interrupted`, and `internal_error`.
User-facing failures still begin with `jeeves:`.

Postcondition validation assumes the implementation stage leaves task work at
`HEAD` and updates the selected issue section before review starts. Validation
failures are recorded with stable per-check categories in `run-manifest.json`
and `jeeves.log`; fix the repo state or issue-file update, then rerun Jeeves
instead of rewriting history automatically.

## Logs And Temp Files

Jeeves appends run details to:

```text
jeeves.log
```

During each run it also prints the opencode web URL:

```sh
OpenCode web: http://192.168.50.166:4096
```

Use `--keep-temp` if you want temp artifacts to remain available after Jeeves
exits. Preserved artifact directories include `run-manifest.json`, which indexes
run metadata plus the relative `event-timeline.jsonl` path, per-issue and
per-stage prompt snapshots, raw outputs, final reports, token usage, elapsed
times, return codes, harness-owned quality gate stdout/stderr artifacts, and
commit hashes when reports provide them.

`event-timeline.jsonl` is the compact debugging view for automation and long
runs. Each line is one redacted JSON event with stable context fields such as
timestamp, run id, iteration number, issue title, stage name, event type, and a
small payload describing assistant summaries, tool calls, token usage,
validation results, failures, and artifact paths.

Resume preserved runs with:

```sh
poetry run python jeeves.py --resume /path/to/run-manifest.json
```

Resume reuses stored command inputs from manifest, validates current repository,
 selected issue file, selected issue title, recorded machine-readable issue
 identity, and expected git branch and commit before any agent run, refuses
 manifests whose last recorded stage already failed, then continues only
 remaining stages for last validated incomplete issue. Resumed stage artifacts append attempt suffixes like
 `iteration-001-review-attempt-02.output` so earlier prompt snapshots and raw
outputs stay available for inspection. When preserved manifest ends in failure or
interrupt, top-level `failure_category` and `failure_message` record stable
classification for automation, and failed stage entries keep matching failure
fields plus artifact paths in `jeeves.log`.

Each selected issue entry in `run-manifest.json` now includes machine-readable
`issue_id`, `status_history`, and optional `issue_lock` metadata. Markdown issue
 files remain source of truth for human-edited status and acceptance criteria;
 Jeeves derives machine metadata from selected file and title and updates it
 automatically during run and resume handling.

Budget checks are retrospective only. Jeeves does not interrupt a running backend
process based on projected usage; it evaluates actual accumulated usage after a
stage finishes and before any later stage starts. Cost limits stay disabled
unless explicit pricing is configured with `--token-price-per-million`.

Normalized artifacts redact common secrets before write, including bearer tokens,
private-key blocks, password-style assignments, credential-like environment
variables, and some provider token prefixes. Raw backend output artifacts remain
raw by design for debugging and resume safety, including stage `.output` files,
prompt snapshots, and quality-gate stdout/stderr captures. `run-manifest.json`
stores redacted copies of text metadata such as final reports and postcondition
messages; it does not rewrite existing artifact files.

## Development

Install the development toolchain with Poetry:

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

Poetry manages both development tooling and runtime packaging for the shared
`jeeves_core` module, including the `textual` dependency used for upcoming TUI
work.
