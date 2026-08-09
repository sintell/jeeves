# Issue 160: Add compact batched acceptance tools

- **Type**: Harness efficiency
- **Status**: Open
- **Priority**: Next
- **Related issues**: Builds on harness-owned acceptance state from Issue 105, acceptance MCP exposure from Issue 106, acceptance tool migration from Issue 108, and acceptance preflight from Issue 153.
- **Problem**: Acceptance MCP output is smaller than code reads, but it still adds model turns and repeated context replay. Recent implementation stages called `acceptance_complete` once per criterion, sometimes 10 times near the end of a stage. Review and implementation prompts also commonly call `acceptance_list` even when only open records or IDs are needed, returning full text for every criterion.
- **What to build**: Add compact and batched acceptance MCP operations so models can inspect and update acceptance state with fewer turns and less output. The tools should include open-only listing and multi-complete operations while preserving the existing single-record tools for compatibility.
- **Observed evidence**: `run-tsrbs_74/iteration-001-implement` called `acceptance_complete` 10 times and called both `acceptance_list` and `acceptance_summary`. Output size was modest, but each separate model step caused the entire accumulated transcript to be replayed from cache. Fewer acceptance turns directly reduce stage token cost.
- **Action plan**: Add `acceptance_open` or equivalent to return only active unchecked records, with optional compact output containing IDs, kind, and short text. Add `acceptance_complete_many` to mark multiple IDs complete in one MCP call. Update implementation and review prompts to prefer compact/open and batched tools. Keep `acceptance_list`, `acceptance_summary`, and single-record mutation tools unchanged. Add acceptance service, MCP server, prompt, and loop tests.
- **Acceptance criteria**:
  - [ ] MCP exposes an open-only acceptance listing tool that omits completed and dropped records by default.
  - [ ] MCP exposes a batched completion tool that accepts multiple criterion IDs and returns compact results.
  - [ ] Existing acceptance tools remain available and keep current behavior.
  - [ ] Implementation prompt prefers compact/open listing and batched completion when available.
  - [ ] Review prompt prefers compact/open listing when mirroring review work into todos.
  - [ ] Batched completion updates manifest acceptance state atomically enough to avoid partial silent success.
  - [ ] Tests cover open-only output, batched completion, invalid IDs, prompt wording, and backward compatibility.
- **Non-goals**: Do not remove existing acceptance tools. Do not change acceptance-state schema unless required for atomic update reporting. Do not infer completion automatically from markdown checkbox edits.
