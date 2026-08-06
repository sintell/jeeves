# Issue 117: Split Textual UI into ui submodules

- **Type**: Refactor
- **Status**: Open
- **Blocked by**: Issue 112, Issue 113
- **Problem**: `tui.py` and `tui_state.py` are both large and each mixes multiple abstraction levels. Formatting helpers, widgets, app orchestration, manifest hydration, task identity, and event ingestion are difficult to locate because they are bundled into only two files.
- **What to build**: Move Textual UI code under `jeeves_core/ui/` and split it into focused modules such as `formatting.py`, `widgets.py`, `state.py`, `app.py`, and `commit_report.py`.
- **Nuances**: Keep view formatting helpers separate from widget classes and from state hydration logic. UI state should depend on provider-neutral issue-domain types instead of parsing ad hoc data shapes inside widgets. Avoid creating tiny files for single helper functions unless they form a coherent group.
- **Action plan**: Extract formatting helpers to `jeeves_core/ui/formatting.py`, move Textual widget classes into `jeeves_core/ui/widgets.py`, pull shared state helper logic out of `jeeves_core/ui/state.py` so the remaining app and state modules stay focused, keep commit-report rendering in `jeeves_core/ui/commit_report.py`, and run `poetry run pytest tests/test_tui_state.py tests/test_cli.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Extracted UI formatting into `jeeves_core/ui/formatting.py`, moved Textual widget classes into `jeeves_core/ui/widgets.py`, and moved shared session-state helper logic into `jeeves_core/ui/state_helpers.py` so `ui/app.py` and `ui/state.py` are both below the mixed-responsibility size threshold. Kept commit-report rendering under `jeeves_core/ui/commit_report.py`. Passed `poetry run pytest tests/test_tui_state.py tests/test_cli.py`, `poetry run pytest tests/test_tui.py`, `poetry run ruff check .`, and `poetry run mypy`. Review notes: none.
- **Acceptance criteria**:
  - [x] Textual UI code lives under `jeeves_core/ui/`.
  - [x] UI formatting helpers are separated from widget classes.
  - [x] App orchestration is separated from session-state ingestion and hydration.
  - [x] Commit-report rendering remains grouped with other UI code instead of sitting at package root.
  - [x] No UI module remains a 1500+ line mixed-responsibility file.
  - [x] `poetry run pytest tests/test_tui_state.py tests/test_cli.py` passes.
  - [x] `poetry run ruff check .` passes.
  - [x] `poetry run mypy` passes.
- **Non-goals**: Do not redesign the TUI layout or interaction model in this issue.
