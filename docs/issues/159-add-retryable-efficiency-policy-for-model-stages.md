# Issue 159: Add retryable efficiency policy for model stages

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Related issues**: Builds on live token budgets from Issue 147, recovery summaries from Issue 150, stage usage diagnostics from Issue 146, and pipeline retry support from Issue 125.
- **Problem**: Live token budgets can stop runaway stages, but terminal budget failures are not ideal for autonomous loops that should keep completing tasks. Current runtime guards also tend to make a failed model stage unsafe to resume. For token efficiency, Jeeves needs a middle path: detect inefficient behavior before the transcript grows huge, end that model session, summarize the issue compactly, and retry the same stage fresh.
- **What to build**: Add a retryable efficiency policy for model stages. The policy should monitor tool output size, cumulative tool output size, step count, broad reads, broad diffs, and repeated known-expensive commands. When a policy limit is exceeded, Jeeves should stop the active backend, record an `efficiency_retry` attempt with usage and a compact diagnostic, then rerun the same stage with a short recovery prompt that explains the violation and cheaper command shape.
- **Observed evidence**: Recent expensive stages were dominated by many small turns after large reads/diffs/gate output. `run-4dhxkj18` had a 5.62M-token implementation stage with 55 steps and 412KB read output. `run-tsrbs_74` review spent 2.33M tokens after broad diff and read output. Hard budget caps would stop work; fresh efficiency retries could keep automation while dropping bloated context.
- **Action plan**: Define model-stage efficiency thresholds in runtime config with conservative defaults. Teach the OpenCode collector to measure per-tool output characters, cumulative output characters, and stage step count from live events. Add an efficiency stop path distinct from `budget_exceeded`, with manifest stage attempt status, recovery-summary artifact, observer events, and retry cursor behavior. Ensure retries have a maximum count to prevent loops. Add tests for large tool output, cumulative output, step-count threshold, retry prompt contents, manifest status, and max-retry terminal behavior.
- **Acceptance criteria**:
  - [ ] Model stages can stop on an efficiency policy violation before reaching hard token budgets.
  - [ ] Violations include at least single tool output size, cumulative tool output size, step count, and known broad diff/read patterns.
  - [ ] Efficiency stops record compact artifacts and usage summaries without marking the issue terminally failed on the first violation.
  - [ ] The same stage is retried with a fresh model session and a short efficiency recovery prompt.
  - [ ] Retry count is bounded and terminal failure remains possible after repeated violations.
  - [ ] TUI/plain observers can show `efficiency_retry` separately from budget failure and user interruption.
  - [ ] Existing budget, review command guard, and quality-gate failure behavior remain compatible.
  - [ ] Tests cover live detection, retry persistence, recovery prompt, and max-retry behavior without real OpenCode.
- **Non-goals**: Do not silently discard model-made file changes. Do not retry indefinitely. Do not replace hard user-configured budgets; this policy should reduce waste before budgets are hit.
