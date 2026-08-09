# Issue 157: Forbid implementation from rerunning configured quality gates

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Related issues**: Builds on harness-owned quality gates from Issue 27, procedural quality-gate pipeline stage from Issue 126, compact quality-gate summaries from Issue 149, and the review gate guard from Issue 148.
- **Problem**: Implementation prompts now say to leave full checks to procedural `quality_gates`, but the shared instructions still also say to run the project quality routine. Recent model stages obeyed the broader instruction and ran full `poetry run pytest`, `poetry run ruff check .`, and `poetry run mypy` inside implementation before the harness ran the same configured gates. Full gate output then entered the model transcript and was paid for again on every later model step.
- **What to build**: When configured procedural quality gates exist, implementation must not run those full gate commands itself. The implementation prompt should clearly allow targeted checks while diagnosing a specific failure, but reserve full configured gates for the procedural stage. Runtime should detect configured full gate invocations during implementation and recover cheaply instead of allowing huge output into the model context.
- **Observed evidence**: In `run-tsrbs_74`, implementation ran `poetry run pytest` inside the model stage and produced about 45KB of tool output before procedural quality gates. Prior expensive stages show the same pattern with full `pytest`, `ruff`, and `mypy` output entering context.
- **Action plan**: Remove or qualify the conflicting implementation instruction that says to run the full project quality routine when `runtime.quality_gates` is non-empty. Add implementation-stage command detection for configured gates and common full-gate commands. Prefer a retryable efficiency outcome that stops the bloated model session, writes a compact diagnostic, and reruns implementation with guidance to use targeted checks only. Keep targeted commands such as a single failing test or focused lint command allowed while fixing a concrete failure. Add prompt, runner, and loop tests.
- **Acceptance criteria**:
  - [ ] Implementation prompt no longer conflicts with procedural `quality_gates` when gates are configured.
  - [ ] Implementation prompt explicitly permits targeted checks while diagnosing a concrete failure.
  - [ ] Runtime detects configured full quality-gate commands invoked during implementation.
  - [ ] Runtime detects common full gates such as full `pytest`, full `ruff`, full `mypy`, and full build/test commands when they are not targeted.
  - [ ] Efficiency handling preserves automation by retrying the implementation stage cheaply or producing a controlled diagnostic before context grows further.
  - [ ] Review-stage gate guard behavior from Issue 148 remains unchanged.
  - [ ] Tests cover configured gate command, common full gate command, allowed targeted check, prompt wording, and retry/diagnostic persistence.
- **Non-goals**: Do not remove procedural quality gates. Do not block targeted test commands needed to repair specific failures. Do not trust model-reported gate success in place of harness-recorded gate results.
