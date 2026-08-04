from __future__ import annotations

from pathlib import Path

from jeeves_core.issue_work import IssueWorkContext, local_issue_work_context
from jeeves_core.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)


def test_build_prompt_includes_instruction_text_issue_path_section_and_report_contract(
    tmp_path: Path,
) -> None:
    instructions = "Line one\nImplemented issue: <selected issue title>\n"
    issue_file = tmp_path / "issues.md"
    issue_text = "\n".join(
        [
            "# Issue 7: Prompt split",
            "",
            "- **Acceptance criteria**:",
            "  - [ ] Split prompt",
        ]
    )

    prompt = build_prompt(
        instructions, local_issue_work_context(issue_file), issue_text
    )

    assert "Task-handling instructions:" in prompt
    assert "Line one\nImplemented issue: <selected issue title>" in prompt
    assert f"Issue file path: {issue_file}" in prompt
    assert f"Issue source ref: {issue_file}" in prompt
    assert "Issue provider type: local" in prompt
    assert f"Editable workfile path: {issue_file.resolve()}" in prompt
    assert issue_text in prompt
    assert "Implemented issue" in prompt
    assert IMPLEMENTATION_REPORT_PREFIXES == ("Implemented issue",)


def test_build_review_prompt_includes_review_scope_format_issue_path_and_contract(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_text = "\n".join(
        [
            "# Issue 7: Prompt split",
            "",
            "- **Acceptance criteria**:",
            "  - [ ] Split prompt",
        ]
    )

    prompt = build_review_prompt(local_issue_work_context(issue_file), issue_text)

    assert "Review only the latest commit on the current branch (HEAD)." in prompt
    assert "Mirror every still-open acceptance criterion into `todowrite`" in prompt
    assert "- [ ] [Review note] <fix needed>" in prompt
    assert f"Issue file path: {issue_file}" in prompt
    assert issue_text in prompt
    assert "Reviewed issue: <selected issue title>" in prompt
    assert REVIEW_REPORT_PREFIXES == ("Reviewed issue",)


def test_default_instructions_require_acceptance_criteria_in_todo_list() -> None:
    from jeeves_core.instructions import DEFAULT_INSTRUCTIONS

    assert (
        "Mirror every still-open acceptance criterion into the active `todowrite`"
        in DEFAULT_INSTRUCTIONS
    )
    assert (
        "mark them completed as soon as the corresponding criterion is"
        in DEFAULT_INSTRUCTIONS
    )


def test_build_prompt_keeps_local_issue_file_path_text_when_workfile_resolves_absolute(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "docs" / "issues").mkdir(parents=True)
    monkeypatch.chdir(repo)
    issue_file = Path("docs/issues/087.md")
    issue_text = "# Issue 87: Prompt path\n"

    prompt = build_prompt(
        "Line one\n", local_issue_work_context(issue_file), issue_text
    )

    assert f"Issue file path: {issue_file}" in prompt
    assert f"Issue file path: {(repo / issue_file).resolve()}" not in prompt
    assert f"Editable workfile path: {(repo / issue_file).resolve()}" in prompt


def test_build_prompt_for_remote_provider_targets_local_workfile_only(
    tmp_path: Path,
) -> None:
    workfile = tmp_path / "materialized-issue.md"
    issue_text = "# Issue 87: Provider prompt\n"

    prompt = build_prompt(
        "/caveman\n",
        IssueWorkContext(
            provider_type="github",
            source_display_ref="github:org/repo#87",
            editable_workfile=workfile,
            source_issue_file=None,
        ),
        issue_text,
    )

    assert "update only the local issue workfile" in prompt
    assert "Issue source ref: github:org/repo#87" in prompt
    assert "Issue provider type: github" in prompt
    assert f"Editable workfile path: {workfile}" in prompt
    assert (
        "Do not update the remote issue body, status, comments, or description."
        in prompt
    )
    assert "Do not add labels to the remote issue; the harness owns labels." in prompt


def test_build_review_prompt_for_remote_provider_prohibits_remote_issue_updates(
    tmp_path: Path,
) -> None:
    workfile = tmp_path / "materialized-issue.md"
    issue_text = "# Issue 87: Provider prompt\n"

    prompt = build_review_prompt(
        IssueWorkContext(
            provider_type="github",
            source_display_ref="github:org/repo#87",
            editable_workfile=workfile,
            source_issue_file=None,
        ),
        issue_text,
    )

    assert (
        "Only update the provided issue section in the local workfile when needed."
        in prompt
    )
    assert (
        "Update only the local workfile. Do not update the remote issue body, "
        "status, comments, or description." in prompt
    )
    assert "Do not add labels to the remote issue; the harness owns labels." in prompt
