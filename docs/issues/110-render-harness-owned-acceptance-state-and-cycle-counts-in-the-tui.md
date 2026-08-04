# Issue 110: Render harness-owned acceptance state and cycle counts in the TUI

- **Type**: TUI state
- **Status**: Open
- **Blocked by**: Issue 105, Issue 109
- **Related issues**: Extends TUI acceptance rendering from Issue 48, Issue 56, and Issue 57 so UI state follows the harness-owned acceptance model and automatic multi-cycle issue execution.
- **Problem**: The current TUI acceptance view is fed primarily by markdown-derived acceptance snapshots and issue-state transitions that assume one implementation/review pass per issue. Once the harness owns acceptance state and can loop the same issue across multiple cycles, the TUI needs to reflect persisted criteria and cycle counts directly so users can see why the issue is still active.
- **What to build**: Update TUI observer payloads, hydration, and rendering so acceptance criteria panels read harness-owned persisted acceptance state and display the current cycle count plus configured cap for the selected issue. The UI should make it obvious when the issue is in a follow-up cycle because unresolved criteria remain after review.
- **Nuances**: Keep startup hydration compatible with older manifests that only have markdown-derived acceptance snapshots. Avoid duplicating two competing acceptance lists in the detail pane. The UI should distinguish review-note criteria from implementation criteria if the persisted state includes that metadata. Cycle metrics must remain stable across resume, planned-snapshot refreshes, and provider-backed workfile path changes.
- **Action plan**: Extend observer and manifest-derived TUI state to carry persisted acceptance records and per-issue cycle counts; update task-card summaries and detail panels to render those values; preserve compatibility fallback for older manifests; add focused TUI and TUI-state tests; then run `poetry run pytest tests/test_tui.py tests/test_tui_state.py tests/test_cli.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**:
- **Acceptance criteria**:
  - [ ] TUI acceptance panels render harness-owned persisted acceptance state when available.
  - [ ] TUI shows the current issue cycle count and configured cycle cap for active issues.
  - [ ] Follow-up cycles caused by unresolved criteria are visible in the task detail or status summary.
  - [ ] Older manifests without persisted acceptance state still hydrate through a compatibility path.
  - [ ] `poetry run pytest tests/test_tui.py tests/test_tui_state.py tests/test_cli.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not redesign the entire TUI layout. Do not add non-acceptance MCP tool displays in this issue.
