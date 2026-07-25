from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jeeves_core.issues import (
    extract_issue_by_title,
    extract_next_issue,
    parse_issue_sections,
)


def write_issues(tmp_path: Path, content: str) -> Path:
    issues_file = tmp_path / "issues.md"
    issues_file.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return issues_file


def test_extract_next_issue_selects_first_issue_with_open_acceptance(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: First open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] First task

        # Issue 2: Later open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )

    issue_text = extract_next_issue(issues_file)

    assert issue_text is not None
    assert issue_text.startswith("# Issue 1: First open issue\n")


def test_parse_issue_sections_returns_ordered_sections_with_exact_text(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        Intro text outside issues.

        # Issue 1: First open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [x] Done task
          - [ ] First task

        # Issue 2: Later open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )

    sections = parse_issue_sections(issues_file)

    assert [section.title for section in sections] == [
        "# Issue 1: First open issue",
        "# Issue 2: Later open issue",
    ]
    assert sections[0].body == (
        "\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Done task\n"
        "  - [ ] First task\n"
        "\n"
    )
    assert sections[0].text == (
        "# Issue 1: First open issue\n"
        "\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Done task\n"
        "  - [ ] First task\n"
        "\n"
    )
    assert sections[0].status == "Open"
    assert sections[0].acceptance_lines == (
        "  - [x] Done task\n",
        "  - [ ] First task\n",
        "\n",
    )
    assert sections[0].has_open_acceptance is True
    assert sections[0].has_open_review_acceptance is False


def test_parse_issue_sections_supports_single_issue_files(tmp_path: Path) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Solo issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Only task
        """,
    )

    sections = parse_issue_sections(issues_file)

    assert len(sections) == 1
    assert sections[0].title == "# Issue 1: Solo issue"
    assert sections[0].has_open_acceptance is True


@pytest.mark.parametrize(
    "terminal_status",
    [
        "Closed",
        "Superseded",
        "Cancelled",
        "Rejected",
        "Won't do",
        "Wont do",
        "Done",
    ],
)
def test_extract_next_issue_skips_terminal_statuses(
    tmp_path: Path, terminal_status: str
) -> None:
    issues_file = write_issues(
        tmp_path,
        f"""
        # Issue 1: Terminal issue

        - **Status**: {terminal_status}
        - **Acceptance criteria**:
          - [ ] Should be skipped

        # Issue 2: Next open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Should be selected
        """,
    )

    issue_text = extract_next_issue(issues_file)

    assert issue_text is not None
    assert issue_text.startswith("# Issue 2: Next open issue\n")


def test_extract_next_issue_selects_terminal_issue_with_open_review_note(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Terminal review fix

        - **Status**: Closed
        - **Acceptance criteria**:
          - [ ] [Review note] Follow-up fix

        # Issue 2: Later open issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Normal follow-up
        """,
    )

    issue_text = extract_next_issue(issues_file)

    assert issue_text is not None
    assert issue_text.startswith("# Issue 1: Terminal review fix\n")


def test_parse_issue_sections_marks_terminal_review_note_as_open(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Terminal review fix

        - **Status**: Closed pending note
        - **Acceptance criteria**:
          - [ ] [Review note] Follow-up fix
        """,
    )

    sections = parse_issue_sections(issues_file)

    assert len(sections) == 1
    assert sections[0].status == "Closed pending note"
    assert sections[0].has_open_acceptance is True
    assert sections[0].has_open_review_acceptance is True


def test_extract_issue_by_title_requires_exact_heading_match(tmp_path: Path) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Alpha

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Alpha task

        # Issue 2: Alpha extended

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Alpha extended task
        """,
    )

    issue_text = extract_issue_by_title(issues_file, "# Issue 1: Alpha")

    assert issue_text is not None
    assert issue_text.startswith("# Issue 1: Alpha\n")
    assert "# Issue 2: Alpha extended" not in issue_text


def test_extract_issue_by_title_returns_none_for_non_exact_match(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Alpha

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Alpha task
        """,
    )

    assert extract_issue_by_title(issues_file, "# Issue 1: Alp") is None
