# Issue 146: Add model-stage token usage diagnostics

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Problem**: Token spikes are hard to diagnose from the current artifacts. Jeeves records final token totals and raw OpenCode JSON output, but it does not produce a compact per-stage diagnosis that explains whether cost came from the initial prompt, repeated cached context, tool-output growth, broad reads, test output, retries, or review loops. The inspected runs show this gap clearly: one preserved implementation prompt was only about 8.7 KB, while its raw OpenCode output was about 1.7 MB; that same stage had roughly 90 model steps and about 12.7M total tokens, mostly cache-read. The top-level `jeeves.log` also showed hundreds of stage summaries where cache-read dominated total tokens.
- **What to build**: Add a compact machine-readable and human-readable token diagnostics artifact for every model stage. The diagnostics should summarize OpenCode step token events, tool usage, model-visible tool output size, prompt size, output artifact size, and the biggest token/output contributors without requiring a human or model to read the raw `*.output` transcript.
- **Observed evidence**: The preserved `.jeeves/runs/run-njlmjct6/iteration-001-implement/iteration-001-implement.prompt.md` was small compared with `.output`. Tool output in that run was dominated by `read`, `bash`, and `grep`, while later steps each paid the accumulated context again as cache-read. The global OpenCode stats also showed cache-read much larger than non-cached input.
- **Action plan**: Parse raw model output after stage completion or interruption, aggregate `step_finish` token events, count `tool_use` events by tool, sum and rank tool-output character counts, record prompt/output artifact sizes, and emit `usage-summary.json` plus `usage-summary.md` beside the existing prompt and output artifacts. Add manifest artifact references and short log lines that point to the summary. Keep the parser tolerant of older event shapes and missing token fields.
- **Acceptance criteria**:
  - [ ] Every model stage writes `usage-summary.json` with total steps, total/input/output/reasoning/cache-read/cache-write tokens, max step tokens, prompt byte count, output byte count, tool counts, and top tool-output contributors.
  - [ ] Every model stage writes `usage-summary.md` with the same diagnosis in a short human-readable form suitable for TUI/detail display and resume inspection.
  - [ ] Interrupted or failed model stages still write a best-effort summary from whatever raw output exists.
  - [ ] The run manifest records the usage summary artifacts for each model stage.
  - [ ] The top-level log includes one compact diagnostic line per model stage, including cache-read share and largest tool-output source.
  - [ ] Tests cover normal completion, missing token events, malformed raw lines, and interrupted partial output.
  - [ ] `poetry run pytest` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not change model behavior, prompts, budget enforcement, OpenCode invocation, or artifact retention policy. Do not remove raw output artifacts; this issue only adds compact diagnostics.
