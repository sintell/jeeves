# Issue 2: Add issue parser characterization tests

- **Type**: Test
- **Status**: Open
- **Blocked by**: Issue 1
- **Related issues**: Protects Issue 6 from changing issue selection behavior. Complements Issue 3 and Issue 4 by covering another pure subsystem before module extraction.
- **Problem**: Issue selection currently contains important domain behavior, including terminal-status skipping and review-note follow-up handling, but it has no automated tests.
- **What to build**: Add pytest coverage for the current issue parsing and selection behavior without changing production behavior.
- **Action plan**: Add focused pytest characterization coverage for `extract_next_issue` and `extract_issue_by_title` using temporary issue files, exercise terminal-status and `[Review note]` selection paths without changing parser logic, and run `poetry run pytest tests/test_issues.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Added `tests/test_issues.py` characterization coverage for `extract_next_issue` and `extract_issue_by_title` using temporary issue files, including first-open selection, terminal-status skipping, terminal review-note follow-up selection, and exact heading matching. Passed `poetry run pytest tests/test_issues.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Acceptance criteria**:
  - [x] Tests cover selecting the first issue with unchecked acceptance criteria.
  - [x] Tests cover skipping terminal statuses such as `Closed`, `Superseded`, `Rejected`, `Won't do`, `Wont do`, and `Done`.
  - [x] Tests cover selecting a terminal issue when it has an unchecked `[Review note]` criterion.
  - [x] Tests cover exact-title extraction with `extract_issue_by_title`.
  - [x] Tests use temporary files or pure fixtures and do not depend on live OpenCode.
  - [x] `poetry run pytest tests/test_issues.py` passes.
  - [x] `poetry run ruff check .` passes.
  - [x] `poetry run mypy` passes or the issue records any intentional baseline limitation in `Results`.
- **Non-goals**: Do not refactor issue parsing into a new module in this issue. Do not alter the Markdown issue schema.
