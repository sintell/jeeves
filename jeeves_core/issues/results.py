from __future__ import annotations

from pathlib import Path

from jeeves_core.issues.models import CompletionPublication

RESULTS_FIELD_PREFIX = "- **Results**:"
RESULTS_BLOCK_START = "<!-- jeeves:completion-report:start -->"
RESULTS_BLOCK_END = "<!-- jeeves:completion-report:end -->"


def completion_publication_marker(task_key: str) -> str:
    return f"<!-- jeeves:completion-report task={task_key} -->"


def render_completion_publication(publication: CompletionPublication) -> str:
    lines = [
        publication.marker,
        "Jeeves completion report",
        "",
        (
            f"- Implementation commit: `{publication.implementation_commit}`"
            if publication.implementation_commit
            else "- Implementation commit: not recorded before commit stage"
        ),
        f"- Implementation work: {publication.implementation_work_summary}",
        f"- Quality gates: {publication.quality_gates}",
        f"- Assumptions: {publication.assumptions}",
        f"- Follow-up: {publication.follow_up}",
        f"- Review findings: {publication.review_findings}",
        f"- Review notes: {publication.review_notes}",
    ]
    return "\n".join(lines)


def publish_local_issue_result(
    issue_file: Path,
    *,
    issue_heading: str,
    publication: CompletionPublication,
) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    updated_text = update_issue_results_block(
        issue_text,
        issue_heading=issue_heading,
        managed_result=render_completion_publication(publication),
    )
    issue_file.write_text(updated_text, encoding="utf-8")


def update_issue_results_block(
    issue_text: str,
    *,
    issue_heading: str,
    managed_result: str,
) -> str:
    from jeeves_core.issues.parsing import is_issue_heading

    lines = issue_text.splitlines(keepends=True)
    section_start: int | None = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        stripped = line.rstrip("\n")
        if stripped == issue_heading:
            section_start = index
            continue
        if section_start is not None and is_issue_heading(line):
            section_end = index
            break
    if section_start is None:
        raise ValueError(f"issue heading not found: {issue_heading}")

    results_index: int | None = None
    next_field_index: int | None = None
    acceptance_index: int | None = None
    for index in range(section_start + 1, section_end):
        line = lines[index]
        if line.startswith(RESULTS_FIELD_PREFIX):
            results_index = index
            continue
        if line.startswith("- **Acceptance criteria**:") and acceptance_index is None:
            acceptance_index = index
        if results_index is not None and line.startswith("- **"):
            next_field_index = index
            break

    if results_index is None:
        insert_at = acceptance_index if acceptance_index is not None else section_end
        lines.insert(insert_at, RESULTS_FIELD_PREFIX + "\n")
        results_index = insert_at
        section_end += 1
        next_field_index = (
            acceptance_index + 1 if acceptance_index is not None else section_end
        )

    if next_field_index is None:
        next_field_index = section_end

    managed_block = _indented_results_block(managed_result)
    body_start = results_index + 1
    body_end = next_field_index
    body_lines = lines[body_start:body_end]
    block_start_index: int | None = None
    block_end_index: int | None = None
    for offset, line in enumerate(body_lines):
        stripped = line.strip()
        if stripped == RESULTS_BLOCK_START:
            block_start_index = offset
        if stripped == RESULTS_BLOCK_END:
            block_end_index = offset
            break
    if block_start_index is not None and block_end_index is not None:
        body_lines = (
            body_lines[:block_start_index]
            + managed_block
            + body_lines[block_end_index + 1 :]
        )
    else:
        body_lines = managed_block + body_lines
    lines[body_start:body_end] = body_lines
    return "".join(lines)


def _indented_results_block(text: str) -> list[str]:
    block_lines = [f"  {RESULTS_BLOCK_START}\n"]
    for line in text.splitlines():
        block_lines.append(f"  {line}\n" if line else "\n")
    block_lines.append(f"  {RESULTS_BLOCK_END}\n")
    return block_lines
