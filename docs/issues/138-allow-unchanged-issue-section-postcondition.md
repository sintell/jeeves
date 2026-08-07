# Issue 138: Allow unchanged issue section postcondition

- **Type**: Harness reliability
- **Status**: Done
- **Priority**: Next
- **Related issues**: Follow-up to Issue 28 postcondition validation. Issue 137 can make unchanged local issue sections more visible because successful implementation commits may now skip review/finalization paths that used to spend another model pass.
- **Problem**: Jeeves currently fails an otherwise successful implementation when the selected issue section text is unchanged after the implementation stage. The fatal error is `jeeves: validation_failed: implementation postcondition issue_section_not_updated: selected issue section was not updated after implementation`. This is too strict for valid tasks where implementation work is complete, acceptance state is updated through harness-owned tools, or there is no useful issue-file edit to make.
- **What to build**: Lift the fatal selected-issue-section-update restriction while preserving the useful implementation postconditions for branch, commit existence, HEAD/report consistency, and missing issue sections. Jeeves should still record whether the selected section changed, but an unchanged section must not classify the run as `validation_failed`.
- **Action plan**: Add a non-fatal implementation postcondition status for unchanged issue sections, keep `issue_section_missing` and git commit/branch mismatches fatal, preserve manifest/log recording for `issue_section_not_updated`, extend postcondition coverage for unchanged and still-fatal cases, and run `poetry run pytest tests/test_postconditions.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Changed implementation postconditions so unchanged selected issue sections now record `issue_section_not_updated` with non-fatal `observed` status while `issue_section_missing`, branch mismatch, missing commit, and HEAD/commit mismatch remain fatal. Extended postcondition tests to cover unchanged-section success plus the preserved fatal cases, and passed `poetry run pytest tests/test_postconditions.py`, `poetry run ruff check .`, and `poetry run mypy`. Review notes: none.
- **Acceptance criteria**:
  - [ ] An implementation stage with valid branch/commit postconditions no longer fails solely because the selected issue section text is unchanged.
  - [ ] `issue_section_missing` still fails validation with the existing clear message.
  - [ ] Branch mismatch, missing commit, and HEAD/reported-commit mismatch postconditions keep their existing fatal behavior.
  - [ ] The run manifest and log still record an `issue_section_not_updated` or equivalent result so unchanged-section behavior remains observable.
  - [ ] Tests cover an unchanged selected issue section completing without `validation_failed`.
  - [ ] `poetry run pytest tests/test_postconditions.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not remove implementation git validation. Do not require agents to edit local markdown when harness-owned acceptance state is authoritative. Do not change review postconditions.
