from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jeeves_core.config import IssueSourceConfig
from jeeves_core.issues import (
    ISSUE_WORKFILE_DIRECTORY,
    SYNTHETIC_ACCEPTANCE_TEXT,
    AcceptanceCriterionItem,
    IssueRef,
    ensure_local_issue_file_acceptance,
    extract_issue_by_title,
    extract_next_issue,
    find_next_issue,
    issue_heading_native_id,
    issue_source_description,
    local_issue_ref,
    local_markdown_issue_provider,
    materialize_remote_issue_work_context,
    parse_issue_sections,
    planned_issue_snapshot,
    remote_issue_matches_labels,
    synthesize_issue_document_acceptance,
)


def write_issues(tmp_path: Path, content: str) -> Path:
    issues_file = tmp_path / "issues.md"
    issues_file.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return issues_file


def write_issue_file(path: Path, content: str) -> Path:
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return path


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


def test_issue_heading_native_id_uses_stable_issue_number() -> None:
    assert issue_heading_native_id("# Issue 83: Mutable title") == "83"
    assert issue_heading_native_id("## Issue ABC-12: Remote mirror") == "ABC-12"


def test_issue_ref_round_trip_preserves_identity_for_supported_providers(
    tmp_path: Path,
) -> None:
    local_path = tmp_path / "083-local.md"
    refs = (
        IssueRef.for_local_markdown(local_path, native_issue_id="83"),
        IssueRef.for_github("octo-org/jeeves", 83),
        IssueRef.for_forgejo("forgejo.example/jeeves/core", 84),
        IssueRef.for_jira("jira.example.com", "JEEVES-85"),
    )

    for issue_ref in refs:
        restored = IssueRef.from_dict(issue_ref.to_dict())

        assert restored == issue_ref
        assert restored.stable_key == issue_ref.stable_key


def test_local_issue_ref_uses_file_and_issue_number_not_title(tmp_path: Path) -> None:
    issue_file = tmp_path / "083-local.md"

    first = local_issue_ref(issue_file, "# Issue 83: Original title")
    second = local_issue_ref(issue_file, "# Issue 83: Renamed title")

    assert first.native_issue_id == "83"
    assert second.native_issue_id == "83"
    assert first.stable_key == second.stable_key
    assert first.provider_source == str(issue_file.resolve())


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
    assert sections[0].priority is None
    assert sections[0].acceptance_lines == (
        "  - [x] Done task\n",
        "  - [ ] First task\n",
        "\n",
    )
    assert sections[0].acceptance_total_count == 2
    assert sections[0].acceptance_completed_count == 1
    assert sections[0].acceptance_open_count == 1
    assert sections[0].acceptance_open_review_count == 0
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


def test_find_next_issue_selects_priority_next_before_earlier_file(
    tmp_path: Path,
) -> None:
    write_issue_file(
        tmp_path / "029-normal.md",
        """
        # Issue 29: Normal next issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Normal task
        """,
    )
    priority_issue = write_issue_file(
        tmp_path / "046-priority.md",
        """
        # Issue 46: Priority issue

        - **Status**: Open
        - **Priority**: Next
        - **Acceptance criteria**:
          - [ ] Priority task
        """,
    )

    selection = find_next_issue(IssueSourceConfig(None, tmp_path))

    assert selection is not None
    assert selection.issue_file == priority_issue
    assert selection.text.startswith("# Issue 46: Priority issue\n")
    assert selection.task is not None
    assert selection.task.issue_ref.native_issue_id == "46"
    assert selection.work_context is not None
    assert selection.work_context.editable_file == priority_issue
    assert selection.work_context.mode == "local"
    assert selection.ref is not None
    assert selection.ref.issue_file == priority_issue.resolve()
    assert selection.ref.heading == "# Issue 46: Priority issue"
    assert selection.ref.title == "Priority issue"


def test_find_next_issue_selects_priority_next_before_earlier_section(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Normal next issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Normal task

        # Issue 2: Priority issue

        - **Status**: Open
        - **Priority**: Next
        - **Acceptance criteria**:
          - [ ] Priority task
        """,
    )

    selection = find_next_issue(IssueSourceConfig(issues_file, None))

    assert selection is not None
    assert selection.issue_file == issues_file
    assert selection.text.startswith("# Issue 2: Priority issue\n")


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


def test_planned_issue_snapshot_returns_metadata_and_acceptance_counts(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Normal task

        - **Status**: Open
        - **Acceptance criteria**:
          - [x] Done task
          - [ ] Remaining task
          - [ ] [Review note] Follow-up note

        # Issue 2: Later task

        - **Status**: In progress
        - **Acceptance criteria**:
          - [ ] Another task
        """,
    )

    planned = planned_issue_snapshot(IssueSourceConfig(issues_file, None), limit=1)

    assert len(planned) == 1
    assert planned[0].issue_file == issues_file
    assert planned[0].heading == "# Issue 1: Normal task"
    assert planned[0].display_title == "Normal task"
    assert planned[0].source_order == 1
    assert planned[0].status == "Open"
    assert planned[0].ref is not None
    assert planned[0].ref.issue_file == issues_file.resolve()
    assert planned[0].ref.heading == "# Issue 1: Normal task"
    assert planned[0].ref.title == "Normal task"
    assert planned[0].acceptance_criteria.total_count == 3
    assert planned[0].acceptance_criteria.completed_count == 1
    assert planned[0].acceptance_criteria.open_count == 2
    assert planned[0].acceptance_criteria.open_review_note_count == 1
    assert planned[0].acceptance_criteria.items == (
        AcceptanceCriterionItem(text="Done task", checked=True),
        AcceptanceCriterionItem(text="Remaining task", checked=False),
        AcceptanceCriterionItem(text="[Review note] Follow-up note", checked=False),
    )
    assert planned[0].task is not None
    assert planned[0].task.title == "Normal task"
    assert planned[0].task.issue_ref.display_ref == "Issue 1"
    assert planned[0].task.body_text == (
        "\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Done task\n"
        "  - [ ] Remaining task\n"
        "  - [ ] [Review note] Follow-up note\n"
        "\n"
    )
    assert planned[0].task.source_order == 1
    assert planned[0].task.issue_text.startswith("# Issue 1: Normal task\n")
    assert planned[0].task.acceptance_summary == planned[0].acceptance_criteria
    assert not hasattr(planned[0].task, "parsed_issue")


def test_planned_issue_snapshot_limits_requested_iterations_for_directory_source(
    tmp_path: Path,
) -> None:
    first_issue = write_issue_file(
        tmp_path / "029-normal.md",
        """
        # Issue 29: Normal task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Normal task
        """,
    )
    priority_issue = write_issue_file(
        tmp_path / "046-priority.md",
        """
        # Issue 46: Priority task

        - **Status**: Open
        - **Priority**: Next
        - **Acceptance criteria**:
          - [ ] Priority task
        """,
    )
    third_issue = write_issue_file(
        tmp_path / "047-normal.md",
        """
        # Issue 47: Later task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Later task
        """,
    )

    planned = planned_issue_snapshot(IssueSourceConfig(None, tmp_path), limit=2)

    assert [entry.issue_file for entry in planned] == [priority_issue, first_issue]
    assert [entry.heading for entry in planned] == [
        "# Issue 46: Priority task",
        "# Issue 29: Normal task",
    ]
    assert [entry.source_order for entry in planned] == [2, 1]
    assert third_issue not in [entry.issue_file for entry in planned]


def test_planned_issue_snapshot_returns_all_actionable_issues_without_limit(
    tmp_path: Path,
) -> None:
    first_issue = write_issue_file(
        tmp_path / "029-normal.md",
        """
        # Issue 29: Normal task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Normal task
        """,
    )
    priority_issue = write_issue_file(
        tmp_path / "046-priority.md",
        """
        # Issue 46: Priority task

        - **Status**: Open
        - **Priority**: Next
        - **Acceptance criteria**:
          - [ ] Priority task
        """,
    )
    second_issue = write_issue_file(
        tmp_path / "047-normal.md",
        """
        # Issue 47: Later task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Later task
        """,
    )
    third_issue = write_issue_file(
        tmp_path / "048-normal.md",
        """
        # Issue 48: Another task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Another task
        """,
    )
    fourth_issue = write_issue_file(
        tmp_path / "049-normal.md",
        """
        # Issue 49: Final task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Final task
        """,
    )

    planned = planned_issue_snapshot(IssueSourceConfig(None, tmp_path))

    assert [entry.issue_file for entry in planned] == [
        priority_issue,
        first_issue,
        second_issue,
        third_issue,
        fourth_issue,
    ]


def test_planned_issue_snapshot_skips_terminal_status_without_review_note(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Closed done

        - **Status**: Closed
        - **Acceptance criteria**:
          - [ ] Skip this task

        # Issue 2: Closed review fix

        - **Status**: Done
        - **Acceptance criteria**:
          - [ ] [Review note] Include this task

        # Issue 3: Open task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Include this too
        """,
    )

    planned = planned_issue_snapshot(IssueSourceConfig(issues_file, None), limit=5)

    assert [entry.heading for entry in planned] == [
        "# Issue 2: Closed review fix",
        "# Issue 3: Open task",
    ]

def test_local_markdown_issue_provider_supports_single_file_and_directory(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Single file issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Single file task
        """,
    )
    issues_dir = tmp_path / "issue-dir"
    issues_dir.mkdir()
    first_file = write_issue_file(
        issues_dir / "001-first.txt",
        """
        # Issue 1: Directory issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Directory task
        """,
    )

    file_provider = local_markdown_issue_provider(IssueSourceConfig(issues_file, None))
    dir_provider = local_markdown_issue_provider(IssueSourceConfig(None, issues_dir))

    assert file_provider.issue_files() == (issues_file,)
    assert dir_provider.issue_files() == (first_file,)


def test_local_markdown_issue_provider_description_uses_configured_path(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Path description

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Keep description
        """,
    )

    assert issue_source_description(IssueSourceConfig(issues_file, None)) == str(
        issues_file
    )
    assert issue_source_description(IssueSourceConfig(None, tmp_path)) == str(tmp_path)


def test_provider_refs_keep_duplicate_titles_distinct_across_files(
    tmp_path: Path,
) -> None:
    first_issue = write_issue_file(
        tmp_path / "029-alpha.md",
        """
        # Issue 29: Shared title

        - **Status**: Open
        - **Priority**: Next
        - **Acceptance criteria**:
          - [ ] First task
        """,
    )
    second_issue = write_issue_file(
        tmp_path / "030-beta.md",
        """
        # Issue 30: Shared title

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )

    selection = find_next_issue(IssueSourceConfig(None, tmp_path))
    planned = planned_issue_snapshot(IssueSourceConfig(None, tmp_path), limit=2)

    assert selection is not None
    assert selection.issue_file == first_issue
    assert selection.ref is not None
    assert selection.ref.issue_file == first_issue.resolve()
    assert selection.ref.title == "Shared title"
    assert len(planned) == 2
    assert planned[0].ref is not None
    assert planned[1].ref is not None
    assert planned[0].ref != planned[1].ref
    assert planned[0].ref.issue_file == first_issue.resolve()
    assert planned[1].ref.issue_file == second_issue.resolve()
    assert planned[0].ref.title == planned[1].ref.title == "Shared title"


def test_find_next_issue_synthesizes_local_acceptance_once_and_sets_work_context(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Missing acceptance

        - **Status**: Open
        - **Results**:
        """,
    )

    first_selection = find_next_issue(IssueSourceConfig(issues_file, None))
    second_selection = find_next_issue(IssueSourceConfig(issues_file, None))
    updated_text = issues_file.read_text(encoding="utf-8")

    assert first_selection is not None
    assert second_selection is not None
    assert first_selection.work_context is not None
    assert first_selection.work_context.workfile_path == issues_file
    assert first_selection.work_context.source_issue_file == issues_file
    assert first_selection.work_context.selected_issue_text == first_selection.text
    assert first_selection.work_context.source_display_label == str(issues_file)
    assert first_selection.text == second_selection.text
    assert updated_text.count(SYNTHETIC_ACCEPTANCE_TEXT) == 1
    assert parse_issue_sections(issues_file)[0].acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text=SYNTHETIC_ACCEPTANCE_TEXT,
            checked=False,
        ),
    )


def test_planned_issue_snapshot_includes_synthesized_acceptance_for_local_issue(
    tmp_path: Path,
) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Missing acceptance

        - **Status**: Open
        """,
    )

    planned = planned_issue_snapshot(IssueSourceConfig(issues_file, None), limit=1)

    assert len(planned) == 1
    assert planned[0].acceptance_criteria.items == (
        AcceptanceCriterionItem(
            text=SYNTHETIC_ACCEPTANCE_TEXT,
            checked=False,
        ),
    )


def test_materialize_remote_issue_work_context_creates_resume_safe_workfile(
    tmp_path: Path,
) -> None:
    issue_text = textwrap.dedent(
        """
        # Issue 91: Remote missing acceptance

        - **Status**: Open
        - **Problem**: Remote issue body stays read-only.
        """
    ).lstrip("\n")

    first_context = materialize_remote_issue_work_context(
        artifact_dir=tmp_path,
        provider_ref="github:octo/repo#91",
        source_display_label="GitHub octo/repo#91",
        issue_text=issue_text,
    )
    second_context = materialize_remote_issue_work_context(
        artifact_dir=tmp_path,
        provider_ref="github:octo/repo#91",
        source_display_label="GitHub octo/repo#91",
        issue_text=issue_text,
    )

    assert first_context.workfile_path == second_context.workfile_path
    assert first_context.workfile_path.parent == tmp_path / ISSUE_WORKFILE_DIRECTORY
    assert first_context.selected_issue_text != issue_text
    assert SYNTHETIC_ACCEPTANCE_TEXT in first_context.selected_issue_text
    assert issue_text == textwrap.dedent(
        """
        # Issue 91: Remote missing acceptance

        - **Status**: Open
        - **Problem**: Remote issue body stays read-only.
        """
    ).lstrip("\n")
    assert first_context.workfile_path.read_text(encoding="utf-8").count(
        SYNTHETIC_ACCEPTANCE_TEXT
    ) == 1


def test_synthesize_issue_document_acceptance_keeps_existing_section_and_preamble(
) -> None:
    original = textwrap.dedent(
        """
        Intro text.

        # Issue 1: Missing acceptance

        - **Status**: Open

        # Issue 2: Existing acceptance

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Existing task
        """
    ).lstrip("\n")

    updated, changed = synthesize_issue_document_acceptance(original)

    assert changed is True
    assert updated.startswith("Intro text.\n\n# Issue 1: Missing acceptance\n")
    assert updated.count(SYNTHETIC_ACCEPTANCE_TEXT) == 1
    assert updated.count("Existing task") == 1


def test_ensure_local_issue_file_acceptance_is_idempotent(tmp_path: Path) -> None:
    issues_file = write_issues(
        tmp_path,
        """
        # Issue 1: Missing acceptance

        - **Status**: Open
        """,
    )

    assert ensure_local_issue_file_acceptance(issues_file) is True
    first_text = issues_file.read_text(encoding="utf-8")
    assert ensure_local_issue_file_acceptance(issues_file) is False
    assert issues_file.read_text(encoding="utf-8") == first_text
def test_remote_issue_matches_labels_requires_all_eligibility_labels() -> None:
    assert (
        remote_issue_matches_labels(
            ["backend", "ready", "triaged"],
            required_labels=("backend", "ready"),
        )
        is True
    )
    assert (
        remote_issue_matches_labels(
            ["backend", "triaged"],
            required_labels=("backend", "ready"),
        )
        is False
    )


def test_remote_issue_matches_labels_skips_claimed_or_done_issues() -> None:
    assert (
        remote_issue_matches_labels(
            ["backend", "ready", "jeeves-claimed"],
            required_labels=("backend", "ready"),
            claim_label="jeeves-claimed",
            done_label="jeeves-done",
        )
        is False
    )
    assert (
        remote_issue_matches_labels(
            ["backend", "ready", "jeeves-done"],
            required_labels=("backend", "ready"),
            claim_label="jeeves-claimed",
            done_label="jeeves-done",
        )
        is False
    )
