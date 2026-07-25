# Issue Authoring Rules

This folder is the issue tracker. Keep one issue per Markdown file.

## File Naming

- Use zero-padded issue numbers plus kebab-case title: `083-queue-architecture-decision-and-pg-boss-activation-plan.md`.
- Never renumber existing issues, even if earlier numbers are missing.
- New issues use the next highest issue number.
- Keep superseded, rejected, and historical issues as files; do not delete them unless explicitly requested.

## File Structure

- Required heading format: `# Issue N: Title`.
- Keep `Source PRD: ../requirements.md` near the top when the issue derives from the PRD.
- Preserve these fields when applicable: `Type`, `Status`, `Priority`, `Blocked by`, `PRD coverage`, `Problem`, `What to build`, `Action plan`, `Results`, `New metrics`, `Acceptance criteria`, `Configuration`, `Non-goals`.
- Use `Priority: Next` sparingly when an issue must run before earlier lexicographic issue files.
- `Results` describes completed implementation history. Do not use it for planned work.
- Unchecked acceptance criteria are allowed for open, superseded, or rejected issues.
- Historical text should stay understandable. If later work supersedes it, label that clearly instead of rewriting history.

## Editing Rules

- Do not create a README index in this folder. The issue files and this `AGENTS.md` are the source of truth.
- Broad documentation references should point to `docs/issues/`.
- References to a specific issue should point directly to that issue file.
- If an issue changes schema, remember to run the schema rebuild required by the repo instructions.
- Preserve issue numbers in prose references such as `Issue 83` unless the surrounding link needs to be updated to the file path.

## Useful Commands

List issue headings:

```sh
rg '^# Issue [0-9]+:' docs/issues
```

Find open acceptance criteria:

```sh
rg '\[ \]' docs/issues
```

Find completed acceptance criteria:

```sh
rg '\[x\]' docs/issues
```

Search for issue metadata:

```sh
rg 'Status|Blocked by|PRD coverage|Acceptance criteria' docs/issues
```

Search for a topic or issue number:

```sh
rg 'Issue 83|pg-boss|review_enrichment' docs/issues
```

Find stale references to the old monolithic tracker:

```sh
rg 'docs/issues\.md|issues\.md'
```

List issue files:

```sh
ls docs/issues
```

Syntax-aware heading search with ast-grep:

```sh
ast-grep --lang markdown -p '# Issue $N: $TITLE' docs/issues
```
