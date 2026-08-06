# Issue 118: Separate persistence and core configuration concerns

- **Type**: Refactor
- **Status**: Open
- **Blocked by**: Issue 112, Issue 113
- **Problem**: Persistence and low-level configuration concerns are readable but still broader than they should be. `run_manifest.py` mixes serialization, persistence, and issue-state reconciliation, while `config.py` mixes schema dataclasses with JSON loading and validation helpers.
- **What to build**: Move manifest, timeline, and runlog code under `jeeves_core/persistence/`, and split configuration into clearer low-level modules under `jeeves_core/core/` so schema/types are separated from config loading and validation.
- **Nuances**: Keep persistence APIs explicit and keep issue-domain logic out of persistence wherever possible. Configuration code should remain low-level and shared, not become another application-layer module. Do not over-split small stable utilities just to satisfy the line target.
- **Action plan**: Extract manifest serialization helpers into `jeeves_core/persistence/manifest_codec.py`, split config schema into `core/config_schema.py` plus loader and validation modules, keep thin compatibility imports where useful, verify persistence still calls issue acceptance APIs instead of owning them, and run `poetry run pytest tests/test_cli.py tests/test_issues.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Extracted manifest serialization into `jeeves_core/persistence/manifest_codec.py`, slimmed `run_manifest.py` to persistence responsibilities plus issue-domain API calls, split config dataclasses/types into `core/config_schema.py` with loader and validation helpers beside a thin compatibility `core/config.py`, updated CLI resume imports, and passed `poetry run pytest tests/test_cli.py tests/test_issues.py`, `poetry run ruff check .`, and `poetry run mypy`.
- **Acceptance criteria**:
  - [ ] Manifest, timeline, and runlog code live under `jeeves_core/persistence/`.
  - [ ] Configuration schema/types are separated from config loading and validation logic.
  - [ ] Persistence modules consume issue-domain APIs without becoming the owner of issue-domain behavior.
  - [ ] Core low-level modules are grouped under `jeeves_core/core/` instead of remaining scattered at package root.
  - [ ] `poetry run pytest tests/test_cli.py tests/test_issues.py` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not redesign manifest contents or user-facing configuration fields in this issue.
