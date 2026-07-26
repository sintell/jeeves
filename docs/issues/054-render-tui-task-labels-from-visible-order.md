# Issue 54: Render TUI task labels from visible order

- **Type**: Harness TUI rendering
- **Status**: Open
- **Blocked by**: Issue 37, Issue 40, Issue 41, Issue 42, Issue 45
- **Related issues**: Builds on planned task snapshots from Issue 37, TUI state from Issue 40, task cards from Issue 42, and runtime integration from Issue 45. Coordinates with Issue 53 because folder refreshes must not reintroduce source-order task labels.
- **Problem**: The TUI task card label currently derives `Task N` from `TuiTaskState.source_order + 1`. `source_order` is planning metadata, can already be one-based, and can include skipped or closed issues. This makes a small visible list render labels such as `Task 6` and `Task 7`, which reads like task renumbering during a run.
- **What to build**: Render `Task N` from the task card's current visible list position while keeping `source_order` only for sorting and stable planning metadata.
- **Action plan**: Pass the visible zero-based card index into the task-summary formatter, render `Task {index + 1}`, leave `TuiTaskState.source_order` unchanged, update affected render signatures only if needed, and add regression tests for sparse and one-based source orders.
- **Acceptance criteria**:
  - [ ] A task list containing two visible cards renders `Task 1` and `Task 2` even when their `source_order` values are `5` and `6`.
  - [ ] Planned-task sorting still uses `source_order` so list order remains deterministic.
  - [ ] Hydrated or resumed tasks preserve their recorded `source_order` values for metadata and sorting.
  - [ ] Folder-refresh behavior from Issue 53 cannot make visible task labels jump because of skipped issue files.
  - [ ] Existing status, iteration, acceptance, selected, and current-card rendering is unchanged except for the `Task N` label.
  - [ ] Tests cover direct render output and a mounted TUI task list with sparse source orders.
  - [ ] `poetry run pytest tests/test_tui.py tests/test_tui_state.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not renumber issue files. Do not change iteration numbering. Do not change manifest `source_order` storage or issue selection order.
