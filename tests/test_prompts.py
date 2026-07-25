from __future__ import annotations

from pathlib import Path

from jeeves_core.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)


def test_build_prompt_includes_instruction_text_issue_path_section_and_report_contract(
    tmp_path: Path,
) -> None:
    instruction_file = tmp_path / "instructions.md"
    instruction_file.write_text(
        "Line one\nImplemented issue: <selected issue title>\n",
        encoding="utf-8",
    )
    issue_file = tmp_path / "issues.md"
    issue_text = "\n".join(
        [
            "# Issue 7: Prompt split",
            "",
            "- **Acceptance criteria**:",
            "  - [ ] Split prompt",
        ]
    )

    prompt = build_prompt(instruction_file, issue_file, issue_text)

    assert "Task-handling instructions:" in prompt
    assert "Line one\nImplemented issue: <selected issue title>" in prompt
    assert f"Issue file path: {issue_file}" in prompt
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

    prompt = build_review_prompt(issue_file, issue_text)

    assert "Review only the latest commit on the current branch (HEAD)." in prompt
    assert "- [ ] [Review note] <fix needed>" in prompt
    assert f"Issue file path: {issue_file}" in prompt
    assert issue_text in prompt
    assert "Reviewed issue: <selected issue title>" in prompt
    assert REVIEW_REPORT_PREFIXES == ("Reviewed issue",)
