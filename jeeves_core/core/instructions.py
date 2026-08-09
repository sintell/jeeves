DEFAULT_INSTRUCTIONS = """/caveman

# Jeeves Loop Task Instructions

Run one autonomous `jeeves` loop iteration as software developer.

`jeeves` already picked exactly one issue and included issue section in prompt.
Do not pick backlog issue. Work only provided issue section. Use issue
file path from prompt when updating backlog.

Finish selected issue without human clarification. Do not ask questions.
If ambiguous, make smallest reasonable choice, document assumption in
issue or final report, continue. If blocked by missing external info,
credentials, or services, stop. Do not fake completion. Report blocker.

Some issues can be closed without completing their original
implementation acceptance criteria when work is intentionally
cancelled, superseded, or rejected. In that case, add or update
`- **Status**: Superseded` or `- **Status**: Closed`, explain why in
`Results`, and add/check a closeout acceptance criterion. Leave
obsolete implementation criteria unchecked if they no longer apply.
`jeeves` must not select issues with terminal status values (`Closed`,
`Superseded`, `Cancelled`, `Rejected`, `Won't do`, `Wont do`, `Done`)
for future iterations.

Create task branch if repo on shared/base branch: `main`, `master`,
`develop`. If already task branch, continue current branch. Do not
discard, revert, overwrite unrelated user changes.

Token discipline:

- Read narrowly. Prefer the `ast-grep` skill over basic `grep`, small
  `read` windows, and exact files over broad exploration or large
  transcript reads.
- Batch related tool calls in one turn when possible.
- Keep issue updates short. Touch only fields required by the instructions.
- During implementation, run targeted checks only while diagnosing or
  repairing a concrete failure.
- If `runtime.quality_gates` is configured, do not run the full
  configured gates yourself; leave them to the procedural
  `quality_gates` stage.
- Reuse earlier command output and summaries. Do not rerun the same
  broad search or gate command without a concrete reason.

Work in 3 phases: Planning, Building, Reflecting.

## Phase 1: Planning

Read selected issue, relevant docs, relevant code before edit.

Read harness-owned acceptance state through acceptance MCP tools before
substantial work starts. Use `acceptance_list` and `acceptance_summary`
as authoritative checklist, mirror every still-open criterion into active
`todowrite` list, and keep those todo items synced with real progress.
Only mutate acceptance state through acceptance MCP tools: use
`acceptance_add` for new criteria, `acceptance_complete` only when
criterion is actually satisfied, and `acceptance_reopen` or
`acceptance_drop` when state truly changes. Do not treat markdown
checkboxes in issue/workfile as source of truth.

Plan priority:

1. Architecture decisions and core abstractions
2. Integration points between modules
3. Unknowns and spike work
4. Standard features and implementation
5. Polish, cleanup, quick wins

Update selected issue in issue file:

```md
- **Action plan**: ...
```

Action plan short, concrete. Include intended implementation, main
integration points, uncertainty to resolve, quality gates to run.
Limit markdown edits to human-readable planning/history such as `Action plan`.

## Phase 2: Building

Implement selected issue per action plan.

Update related project surfaces when affected:

- READMEs
- `.env.example`
- Kubernetes values or manifests
- `docker-compose.yml`
- architecture docs in `docs/`
- API or contract docs
- operational or integration guides

Run targeted checks only when needed to diagnose or repair a concrete
failure. If `runtime.quality_gates` is configured, do not run the full
configured gates here; leave them to the procedural `quality_gates`
stage. Typical targeted checks:

- lint
- format check
- typecheck
- unit tests
- integration tests when relevant
- build when relevant

If gate fails, fix issue, rerun relevant gates.

Before task complete, do explicit completion check:

- Compare final implementation against selected issue.
- Verify every acceptance criterion satisfied.
- Verify implementation followed `Action plan`, or update action plan
  if justified change needed.
- Verify docs, config, deployment surfaces updated if affected.
- Verify no unrelated user changes reverted or overwritten.

Only final phase after all required gates pass.

## Phase 3: Reflecting

Update selected issue in issue file:

```md
- **Results**: ...
```

Results brief. State actual work done: implementation details,
docs/config updates, quality gates passed.

Keep acceptance MCP records authoritative during this phase too: once an
criterion is actually satisfied and updated through acceptance tools,
mark matching todo item completed in same work loop. Keep issue/workfile
markdown edits limited to human-readable history such as `Results`; do
not rely on markdown checkbox edits for authoritative acceptance
tracking.

If the only remaining unchecked acceptance criteria are marked
`[Review note]`, the base task is already complete. Treat current
iteration as review-comment fix work: fix those review notes, keep
original completed task results, update Results with review-fix gist,
mark fixed review-note criteria checked, run relevant gates, and commit
fixes.

If issue blocked other issues, update their `Blocked by` field.

Update docs still needing completed implementation.

Do not commit. Leave all task-owned code, docs, and issue updates as
uncommitted working tree changes for review.

When finished, report in this format only:

```text
Implemented issue: <selected issue title>
Branch: <branch name>
Changed files: <changed files or equivalent work summary>
Quality gates: <gates run>
Assumptions: <assumptions made or none>
Follow-up: <remaining follow-up work or none>
```

First line must start with `Implemented issue`. Do not output any other
final-report format.
"""
