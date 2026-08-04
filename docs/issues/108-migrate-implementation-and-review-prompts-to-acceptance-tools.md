# Issue 108: Migrate implementation and review prompts to acceptance tools

- **Type**: Prompt contract
- **Status**: Open
- **Blocked by**: Issue 105, Issue 107
- **Related issues**: Reworks the task instructions from Issue 18 and provider-backed workfile behavior from Issue 87 so acceptance management flows through harness-owned tools instead of markdown heuristics.
- **Problem**: Current implementation and review prompts tell the model to mirror acceptance criteria into `todowrite` and to mark criteria by editing issue markdown. That leaves the harness dependent on text parsing and lets provider-backed workfiles drift away from actual completion state. Once acceptance state is harness-owned and exposed through MCP, the prompt contract needs to move the model onto those tools explicitly.
- **What to build**: Update implementation and review instructions so the model reads acceptance state through the acceptance MCP tools, adds new criteria through those tools when needed, and marks criteria completed only through those tools when actually satisfied. Keep markdown `Action plan` and `Results` editing for human-readable history, but stop treating markdown checkboxes as the mechanism of record.
- **Nuances**: The prompts still need to keep `todowrite` aligned with open criteria, but the source of truth should become the acceptance tools rather than inline markdown bullets. Review should add high- and medium-priority follow-ups as tool-created review-note criteria instead of relying on local unchecked workfile edits. The model should not be told to modify remote provider bodies directly. Keep the wording compact enough that the new MCP tool instructions do not bloat every backend prompt unnecessarily.
- **Action plan**: Update default implementation instructions and review prompt text to require acceptance-tool usage for reading and mutating acceptance state; keep markdown edits limited to human-readable planning and results; add prompt/report tests that assert the new contract language; then run `poetry run pytest tests/test_prompts.py tests/test_cli.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**:
- **Acceptance criteria**:
  - [ ] Implementation instructions tell the model to use acceptance tools as the authoritative checklist.
  - [ ] Review instructions tell the model to create review follow-up criteria through acceptance tools rather than markdown-only edits.
  - [ ] Prompt text still preserves `todowrite` alignment requirements, but ties them to harness-owned acceptance state.
  - [ ] Markdown issue/workfile edits remain limited to human-readable planning and results rather than authoritative acceptance tracking.
  - [ ] `poetry run pytest tests/test_prompts.py tests/test_cli.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not yet migrate all harness interactions to MCP tools. Do not remove `todowrite` or the existing final report formats in this issue.
