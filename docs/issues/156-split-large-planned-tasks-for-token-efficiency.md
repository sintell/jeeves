# Issue 156: Split large planned tasks for token efficiency

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Related issues**: Builds on planning MCP task materialization from Issue 132, atomic task pipeline execution from Issue 133, the large no-planning guard from Issue 152, and model-stage usage diagnostics from Issue 146.
- **Problem**: Planning currently allows a broad issue with many acceptance criteria and several integration surfaces to remain one atomic task. The latest inspected run kept Issue 134 as one task even though it spans provider protocol design, JSON configuration, GitHub support, Forgejo support, unsupported-provider behavior, README updates, and tests. That preserved automation, but pushed all discovery and implementation into one long model conversation with more than 4M partial implementation tokens before the stage finished.
- **What to build**: Make planning token-aware and more willing to split large or cross-domain work into ordered atomic tasks. The planner should keep small issues single, but should split when an issue has many acceptance criteria, touches multiple domains, has independent provider/config/test/doc slices, or would otherwise force a huge implementation conversation. If the first planning attempt keeps a risky issue single, Jeeves should request a cheap planning retry or fail planning with a compact diagnostic before the expensive implementation stage starts.
- **Observed evidence**: `run-tsrbs_74` planned `Add separate pull request provider capability` as one task with 10 acceptance criteria and then spent about 4.62M partial tokens in `iteration-002-implement.output`. Earlier summaries showed implementation stages above 5M tokens when broad work stayed inside one conversation.
- **Action plan**: Add a planning risk heuristic based on acceptance count, issue text size, related configuration/provider/test/doc keywords, and prior token diagnostics. Thread the risk signal into the planning prompt and planning result validation. Require `planning_keep_single` to include a low-risk rationale when risk is high, otherwise retry planning with explicit split guidance or stop before implementation with a token-efficiency diagnostic. Add tests for small single-task issues, large multi-surface issues that split, risky keep-single rejection, and resume behavior.
- **Acceptance criteria**:
  - [ ] Planning detects risky large issues before implementation using acceptance count, issue size, and multi-domain signals.
  - [ ] Risky issues are biased toward ordered atomic task splits instead of `planning_keep_single`.
  - [ ] A risky `planning_keep_single` result without a convincing low-risk rationale is rejected before implementation starts.
  - [ ] Planning retry or diagnostic remains cheap and does not start implementation first.
  - [ ] Small cohesive issues can still stay one task.
  - [ ] Split tasks preserve source workfile paths and acceptance criteria needed for normal implementation/review/commit cycles.
  - [ ] Tests cover risky split, risky keep-single rejection, small keep-single, and resume from planning state.
- **Non-goals**: Do not remove planning_keep_single. Do not force every multi-file issue to split. Do not change issue ordering, lock behavior, or atomic task execution semantics beyond planning risk handling.
