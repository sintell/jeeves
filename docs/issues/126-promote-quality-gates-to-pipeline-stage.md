# Issue 126: Promote quality gates to pipeline stage

- **Type**: Refactor
- **Status**: Open
- **Blocked by**: Issue 125
- **Problem**: Quality gates currently run as special post-implementation logic inside the iteration loop. That makes resume, interruption handling, observer state, and future stage insertion harder because quality gates are not represented in the same pipeline as implementation and review.
- **What to build**: Convert configured quality gates into a first-class procedural pipeline stage that runs after implementation and before review. The stage should preserve existing command execution, artifact capture, interruption behavior, and cycle behavior while using the generic stage runner from Issue 125.
- **Decomposition check**: This issue only stages existing quality-gate behavior. It does not change implementation/review contracts, add clean-tree requirements, or add commit behavior.
- **Nuances**: Completed gate commands should remain resumable by command order and cycle number. If no quality gates are configured, the stage may be skipped cleanly but should still be representable in the pipeline definition. Observer events should show `quality_gates` as the active stage during command execution and cancellation.
- **Acceptance criteria**:
  - [ ] Quality gates are declared in the ordered pipeline between implementation and review.
  - [ ] Quality-gate command results are recorded through the shared stage artifact/result mechanisms.
  - [ ] Existing stdout/stderr artifacts remain available from the manifest and timeline.
  - [ ] Interruption during a quality gate records `quality_gates` as the interrupted stage.
  - [ ] Resuming skips already completed gate commands for the current issue cycle.
  - [ ] Existing quality-gate tests pass after being updated to the pipeline-stage representation.
  - [ ] `poetry run pytest` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not change configured quality-gate commands, failure classification, or review cycling semantics.
