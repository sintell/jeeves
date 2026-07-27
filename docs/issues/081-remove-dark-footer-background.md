# Issue 81: Remove dark footer background

- **Type**: Harness TUI styling
- **Status**: Open
- **Priority**: Medium
- **Related issues**: Follows the TUI visual cleanup work from Issue 75, Issue 76, and Issue 77. Related to Issue 44 because the footer displays dynamic metrics and keybinding/status information.
- **Problem**: The TUI footer still renders with a dark background that visually competes with the main layout and makes the footer feel heavier than the rest of the interface. This is inconsistent with the lighter completed-card and scrollbar cleanup already applied elsewhere in the TUI.
- **What to build**: Update the TUI footer styling so it no longer uses a dark background. Preserve the existing footer content, layout, metrics, and keybinding/status behavior while making the footer visually blend with the surrounding application theme.
- **Action plan**: Change `#harness-footer` background token to match surrounding harness surface, keep existing footer text/layout logic untouched, add focused TUI regression coverage for footer style/readability/layout invariants, and run targeted pytest checks for TUI behavior.
- **Results**: Switched `#harness-footer` from `$surface-darken-1` to `$surface` so the footer blends with the harness background, kept footer content/update logic unchanged, and added a focused TUI regression test that checks matching surface background, readable contrasting text, preserved minimum height, and unchanged footer text. Passed `poetry run pytest tests/test_tui.py`, `poetry run ruff check jeeves_core/tui.py tests/test_tui.py`, and `poetry run mypy jeeves_core/tui.py tests/test_tui.py`. Review notes: none.
- **Acceptance criteria**:
  - [x] The TUI footer no longer renders with a dark background in the default theme.
  - [x] Footer text, metrics, and keybinding/status content remain readable after the background change.
  - [x] Footer layout, height, and update behavior remain unchanged.
  - [x] No plain-output or backend-runtime behavior changes are introduced.
  - [x] Relevant TUI styling tests, snapshots, or focused regression checks are updated or added if existing coverage observes footer styles.
- **Non-goals**: Do not redesign the footer content or add new metrics/keybindings. Do not change task-card styling, panel layout, scrolling behavior, or TUI lifecycle behavior.
