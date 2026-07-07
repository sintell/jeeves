# Jeeves

Jeeves is a small Python CLI that runs autonomous development iterations with
[`opencode`](https://opencode.ai/). It reads an issues markdown file, selects the
next actionable issue, asks opencode to implement exactly that issue, then runs a
second opencode pass to review the latest commit.

The intended workflow is simple: keep a project backlog in markdown, describe how
tasks should be handled in an instruction file, and let Jeeves process one or more
issues end-to-end.

## Features

- Selects the next issue with open acceptance criteria.
- Skips issues with terminal statuses such as `Closed`, `Superseded`, `Rejected`,
  `Won't do`, or `Done`.
- Passes project-specific task instructions to opencode.
- Streams opencode progress while preserving full raw JSON output in temp files.
- Logs text, tool use, step boundaries, token usage, and elapsed time to
  `jeeves.log`.
- Runs a review pass against the latest commit after implementation.
- Supports review feedback loops by treating unchecked `[Review note]` criteria
  on terminal issues as actionable work.

## Requirements

- Python 3.10 or newer.
- `opencode` installed and available on `PATH`.
- A git repository for the target project.

No Python package installation is required. Jeeves uses only the Python standard
library.

## Usage

```sh
./jeeves.py ISSUES.md instructions.md ITERATIONS
```

Example:

```sh
./jeeves.py backlog.md instructions.md 1
```

Arguments:

- `ISSUES.md`: markdown file containing issue sections.
- `instructions.md`: task-handling instructions passed to opencode.
- `ITERATIONS`: number of issues to process.

Options:

- `--model MODEL`: opencode model to use. Defaults to `openai/gpt-5.4`.
- `--debug`: print parsed opencode event diagnostics while streaming.
- `--keep-temp`: keep temporary opencode output files after the run.

Example with options:

```sh
./jeeves.py backlog.md instructions.md 3 --model openai/gpt-5.5 --keep-temp
```

## Issue Format

Jeeves looks for sections whose heading starts with `## Issue ` and contains a
colon. It selects the first issue that has an unchecked acceptance criterion.

```md
## Issue 1: Add health check endpoint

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
2. Builds a prompt from the instruction file and issue section.
3. Runs `opencode run --format json` in a pseudo-terminal.
4. Streams live assistant text to the terminal.
5. Writes raw opencode output to a temporary file.
6. Requires a final implementation report beginning with `Implemented issue`.
7. Re-reads the completed issue section.
8. Runs a review prompt against the latest commit.
9. Requires a final review report beginning with `Reviewed issue`.
10. Records token usage and elapsed time in `jeeves.log`.

If opencode exits with a non-zero status or does not produce the expected final
report prefix, Jeeves stops with an error.

## Logs And Temp Files

Jeeves appends run details to:

```text
jeeves.log
```

During each run it also prints commands like:

```sh
tail -f /tmp/jeeves.xxxxx/opencode.output
tail -f /tmp/jeeves.xxxxx/opencode.review.output
```

Use `--keep-temp` if you want those temporary output files to remain available
after Jeeves exits.

## Development

Run the CLI directly from the repository root:

```sh
./jeeves.py --help
```

The project is intentionally dependency-free and currently consists of one Python
module plus the default task instruction file.
