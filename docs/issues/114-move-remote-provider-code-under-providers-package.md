# Issue 114: Move remote provider code under providers package

- **Type**: Refactor
- **Status**: Open
- **Blocked by**: Issue 113
- **Problem**: Remote-provider responsibilities are split awkwardly between provider-specific files and issue-domain code. That blurs the boundary between issue semantics and GitHub, Forgejo, JIRA, or HTTP transport behavior.
- **What to build**: Move GitHub, Forgejo, JIRA, and shared HTTP transport code under `jeeves_core/providers/`, and leave `jeeves_core/issues/` responsible only for provider-neutral issue concepts.
- **Nuances**: Provider-specific lifecycle helpers, publication behavior, and materialization flow should live with provider code or in a small provider-shared module. Avoid new cycles between `issues` and `providers`. Prefer explicit provider-local helpers over another cross-cutting utility bucket.
- **Action plan**: Keep GitHub, Forgejo, JIRA, and shared HTTP transport under `jeeves_core/providers/`; move remote selection and lifecycle helpers out of `jeeves_core/issues/` into provider-owned module; update issue-domain imports to stay provider-neutral; verify no import cycle appears; run `poetry run pytest tests/test_issues.py tests/test_cli.py tests/test_provider_matrix.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Moved remote selection and lifecycle flow from `jeeves_core/issues/remote_provider.py` into new `jeeves_core/providers/remote.py`, kept `jeeves_core/issues/selection.py` provider-neutral, removed stale issue-domain provider dispatch, and passed target pytest, Ruff, and mypy gates.
- **Acceptance criteria**:
  - [x] Remote provider implementations live under `jeeves_core/providers/`.
  - [x] Shared provider HTTP transport lives under `jeeves_core/providers/`.
  - [x] Issue-domain modules no longer contain GitHub-, Forgejo-, or JIRA-specific selection or lifecycle code.
  - [x] Provider code depends on provider-neutral issue-domain types instead of the reverse.
  - [x] No new import cycle is introduced between `issues` and `providers`.
  - [x] `poetry run pytest tests/test_issues.py tests/test_cli.py tests/test_provider_matrix.py` passes.
  - [x] `poetry run ruff check .` passes.
  - [x] `poetry run mypy` passes.
- **Non-goals**: Do not change provider features, request semantics, or user-facing config in this issue.
