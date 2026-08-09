# Issue 158: Bound review diff and context inspection

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Related issues**: Builds on review gate protection from Issue 148, prompt tightening from Issue 151, and usage diagnostics from Issue 146.
- **Problem**: Review must inspect the base-to-working-tree diff, but current behavior can load very large unified diffs and broad surrounding file reads into model context. The latest inspected review ran `git diff --unified=80` and later another `git diff --unified=40`, producing about 93KB of diff output before many targeted reads. Once that diff was in context, every later review step paid for it again as cache-read tokens.
- **What to build**: Make review inspect diffs in a bounded, staged way: start with `git diff --stat` and `git diff --name-only`, then use targeted per-file hunks or small-context diffs for files that need scrutiny. Runtime should detect overly broad review diff commands and ask for a cheaper retry or block them before huge output enters context.
- **Observed evidence**: `run-tsrbs_74/iteration-001-review` spent about 2.33M tokens. Tool output contributors included a 51KB `git diff --unified=80` and a 42KB `git diff --unified=40` command. Review prompt size was small; accumulated diff/read/search output was the cost center.
- **Action plan**: Update `review.md.j2` to require stat/name-only first and targeted file hunks afterward. Add a review command guard that rejects `git diff` invocations with very high unified context or without path limits once changed-file count or diff size is above a threshold. Provide a compact retry diagnostic that says which command was too broad and what bounded command shape to use. Add tests for prompt wording, allowed stat/name-only commands, allowed targeted file diff, blocked high-context full diff, and retry diagnostics.
- **Acceptance criteria**:
  - [ ] Review prompt requires `git diff --stat` and `git diff --name-only` before broad code inspection.
  - [ ] Review prompt directs the model to inspect only targeted file hunks with small context after scope is known.
  - [ ] Runtime detects high-context full-diff commands such as `git diff --unified=40` and `--unified=80` during review.
  - [ ] Runtime permits compact diff-scope commands and targeted per-file diffs.
  - [ ] Efficiency handling preserves automation with a retryable diagnostic instead of terminal failure where safe.
  - [ ] Review still validates the recorded base commit and does not review only HEAD.
  - [ ] Tests cover allowed and blocked review diff commands plus prompt rendering.
- **Non-goals**: Do not remove review. Do not weaken base-commit review correctness. Do not hide changed files from the reviewer; make inspection incremental and bounded instead.
