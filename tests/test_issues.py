from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jeeves_core.config import IssueSourceConfig
from jeeves_core.github_issues import (
    SYNTHETIC_ACCEPTANCE_CRITERION,
    GitHubIssueProvider,
)
from jeeves_core.issues import (
    AcceptanceCriterionItem,
    extract_issue_by_title,
    extract_next_issue,
    find_next_issue,
    parse_issue_sections,
    parse_issue_sections_text,
    planned_issue_snapshot,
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
    assert planned[0].acceptance_criteria.total_count == 3
    assert planned[0].acceptance_criteria.completed_count == 1
    assert planned[0].acceptance_criteria.open_count == 2
    assert planned[0].acceptance_criteria.open_review_note_count == 1
    assert planned[0].acceptance_criteria.items == (
        AcceptanceCriterionItem(text="Done task", checked=True),
        AcceptanceCriterionItem(text="Remaining task", checked=False),
        AcceptanceCriterionItem(text="[Review note] Follow-up note", checked=False),
    )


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


class FakeGitHubTransport:
    def __init__(self, responses: dict[tuple[str, str], object]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str, object | None]] = []

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: object | None = None,
    ) -> object:
        query_string = ""
        if query:
            query_string = "?" + "&".join(
                f"{key}={value}" for key, value in query.items()
            )
        key = (method, f"{path}{query_string}")
        self.calls.append((method, f"{path}{query_string}", payload))
        return self._responses[key]


def github_issue_payload(
    number: int,
    *,
    title: str = "Ship fix",
    body: str = "",
    labels: tuple[str, ...] = ("ready",),
    include_pull_request: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": number,
        "title": title,
        "html_url": f"https://github.com/acme/widgets/issues/{number}",
        "state": "open",
        "body": body,
        "labels": [{"name": label} for label in labels],
    }
    if include_pull_request:
        payload["pull_request"] = {
            "url": "https://api.github.com/repos/acme/widgets/pulls/1"
        }
    return payload


def test_github_provider_lists_eligible_issues_and_materializes_workfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeGitHubTransport(
        {
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            ): [
                github_issue_payload(
                    101,
                    body=(
                        "- **Acceptance criteria**:\n"
                        "  - [ ] Keep original acceptance criteria\n"
                    ),
                    labels=("bug", "ready"),
                ),
                github_issue_payload(102, labels=("ready", "claimed")),
                github_issue_payload(103, labels=("ready", "done")),
                github_issue_payload(104, labels=("bug",), title="Missing label"),
                github_issue_payload(105, include_pull_request=True),
            ]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github_repo="acme/widgets",
        github_labels=("ready",),
        github_claim_label="claimed",
        github_done_label="done",
    )

    provider = GitHubIssueProvider(config, transport=transport)
    issues = provider.list_open_issues()

    assert [issue.number for issue in issues] == [101]
    assert issues[0].identity.provider_source == "acme/widgets"
    assert issues[0].identity.native_issue_id == "101"
    assert issues[0].display_ref == "acme/widgets#101"
    assert provider.issue_file(issues[0]) == (
        tmp_path / ".jeeves" / "github-issues" / "acme" / "widgets" / "101.md"
    )
    text = provider.materialized_issue_text(issues[0])
    assert "# Issue acme/widgets#101: Ship fix" in text
    assert "- **URL**: https://github.com/acme/widgets/issues/101" in text
    assert "- **Labels**: bug, ready" in text
    assert "## Source issue body" in text
    assert "Keep original acceptance criteria" in text


def test_github_provider_synthesizes_acceptance_when_body_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeGitHubTransport(
        {
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            ): [github_issue_payload(201)]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github_repo="acme/widgets",
        github_labels=("ready",),
    )

    issue = GitHubIssueProvider(config, transport=transport).list_open_issues()[0]
    text = GitHubIssueProvider(config, transport=transport).materialized_issue_text(
        issue
    )
    section = parse_issue_sections_text(text)[0]

    assert section.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text=SYNTHETIC_ACCEPTANCE_CRITERION,
            checked=False,
        ),
    )


def test_github_provider_handles_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    first_page = [github_issue_payload(number) for number in range(1, 101)]
    second_page = [github_issue_payload(101)]
    transport = FakeGitHubTransport(
        {
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            ): first_page,
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=2&labels=ready",
            ): second_page,
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github_repo="acme/widgets",
        github_labels=("ready",),
    )

    issues = GitHubIssueProvider(config, transport=transport).list_open_issues()

    assert len(issues) == 101
    assert [call[1] for call in transport.calls] == [
        "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
        "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=2&labels=ready",
    ]


def test_github_provider_claim_and_complete_only_mutate_claim_done_labels() -> None:
    transport = FakeGitHubTransport(
        {
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            ): [github_issue_payload(301, labels=("ready",))],
            ("GET", "/repos/acme%2Fwidgets/issues/301"): github_issue_payload(
                301,
                labels=("ready",),
            ),
            ("POST", "/repos/acme%2Fwidgets/issues/301/labels"): {"ok": True},
            ("GET", "/repos/acme%2Fwidgets/issues/302"): github_issue_payload(
                302,
                labels=("ready", "claimed"),
            ),
            ("POST", "/repos/acme%2Fwidgets/issues/302/labels"): {"ok": True},
            ("DELETE", "/repos/acme%2Fwidgets/issues/302/labels/claimed"): None,
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github_repo="acme/widgets",
        github_labels=("ready",),
        github_claim_label="claimed",
        github_done_label="done",
    )
    provider = GitHubIssueProvider(config, transport=transport)
    done_identity = provider.list_open_issues()[0].identity

    provider.claim(done_identity)
    provider.complete(
        done_identity.__class__(
            provider_name="github",
            provider_source="acme/widgets",
            native_issue_id="302",
            display_ref="acme/widgets#302",
        )
    )

    assert transport.calls == [
        (
            "GET",
            "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            None,
        ),
        ("GET", "/repos/acme%2Fwidgets/issues/301", None),
        ("POST", "/repos/acme%2Fwidgets/issues/301/labels", {"labels": ["claimed"]}),
        ("GET", "/repos/acme%2Fwidgets/issues/302", None),
        ("POST", "/repos/acme%2Fwidgets/issues/302/labels", {"labels": ["done"]}),
        ("DELETE", "/repos/acme%2Fwidgets/issues/302/labels/claimed", None),
    ]


def test_github_issue_source_selection_uses_provider_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeGitHubTransport(
        {
            (
                "GET",
                "/repos/acme%2Fwidgets/issues?state=open&per_page=100&page=1&labels=ready",
            ): [github_issue_payload(401)]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github_repo="acme/widgets",
        github_labels=("ready",),
    )
    monkeypatch.setattr(
        "jeeves_core.github_issues.HttpTransport", lambda **_kwargs: transport
    )

    selection = find_next_issue(config)
    planned = planned_issue_snapshot(config)

    assert selection is not None
    assert selection.identity is not None
    assert selection.identity.provider_name == "github"
    assert selection.identity.provider_source == "acme/widgets"
    assert selection.identity.native_issue_id == "401"
    assert planned[0].heading == "# Issue acme/widgets#401: Ship fix"
