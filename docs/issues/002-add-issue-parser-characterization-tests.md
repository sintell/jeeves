# Issue 2: Add issue parser characterization tests

- **Type**: Test
- **Status**: Open
- **Blocked by**: Issue 1
- **Related issues**: Protects Issue 6 from changing issue selection behavior. Complements Issue 3 and Issue 4 by covering another pure subsystem before module extraction.
- **Problem**: Issue selection currently contains important domain behavior, including terminal-status skipping and review-note follow-up handling, but it has no automated tests.
- **What to build**: Add pytest coverage for the current issue parsing and selection behavior without changing production behavior.
- **Action plan**:
- **Results**:
- **Acceptance criteria**:
  - [ ] Tests cover selecting the first issue with unchecked acceptance criteria.
  - [ ] Tests cover skipping terminal statuses such as `Closed`, `Superseded`, `Rejected`, `Won't do`, `Wont do`, and `Done`.
  - [ ] Tests cover selecting a terminal issue when it has an unchecked `[Review note]` criterion.
  - [ ] Tests cover exact-title extraction with `extract_issue_by_title`.
  - [ ] Tests use temporary files or pure fixtures and do not depend on live OpenCode.
  - [ ] `poetry run pytest tests/test_issues.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes or the issue records any intentional baseline limitation in `Results`.
- **Non-goals**: Do not refactor issue parsing into a new module in this issue. Do not alter the Markdown issue schema.
