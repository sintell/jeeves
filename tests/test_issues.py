from __future__ import annotations

import textwrap
from collections.abc import Mapping
from pathlib import Path

import pytest

from jeeves_core.config import IssueSourceConfig
from jeeves_core.issues import (
    AcceptanceCriterionItem,
    extract_issue_by_title,
    extract_next_issue,
    find_next_issue,
    parse_issue_sections,
    planned_issue_snapshot,
)
from jeeves_core.jira import (
    JiraAuth,
    JiraIssueProvider,
    JiraProviderConfig,
    JiraTransportError,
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


class FakeJiraTransport:
    def __init__(self, responses: dict[tuple[str, str], list[object] | object]) -> None:
        self._responses: dict[tuple[str, str], list[object]] = {}
        for key, value in responses.items():
            if isinstance(value, list):
                self._responses[key] = list(value)
            else:
                self._responses[key] = [value]
        self.calls: list[tuple[str, str, object | None]] = []

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, object] | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> object:
        self.calls.append((method, path, query if query is not None else payload))
        key = (method, path)
        if key not in self._responses or not self._responses[key]:
            raise AssertionError(f"unexpected JIRA call: {method} {path}")
        result = self._responses[key].pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def make_jira_provider(
    transport: FakeJiraTransport, *, required_labels: tuple[str, ...] = ("ready",)
) -> JiraIssueProvider:
    return JiraIssueProvider(
        JiraProviderConfig(
            base_url="https://jira.example.com/",
            jql="project = APP ORDER BY created ASC",
            required_labels=required_labels,
            claim_label="jeeves-in-progress",
            done_label="jeeves-done",
            page_size=2,
        ),
        transport=transport,
    )


def test_jira_provider_fetches_paginated_eligible_issues_and_materializes_plain_text(
) -> None:
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/3/search"): [
                JiraTransportError(
                    "JIRA request failed",
                    method="GET",
                    url="https://jira.example.com/rest/api/3/search",
                    status_code=404,
                ),
                JiraTransportError(
                    "JIRA request failed",
                    method="GET",
                    url="https://jira.example.com/rest/api/3/search",
                    status_code=404,
                ),
            ],
            ("GET", "rest/api/2/search"): [
                {
                    "startAt": 0,
                    "maxResults": 2,
                    "total": 4,
                    "issues": [
                        {
                            "key": "APP-1",
                            "fields": {
                                "summary": "Eligible first",
                                "description": "Investigate root cause.",
                                "status": {"name": "To Do"},
                                "priority": {"name": "High"},
                                "labels": ["ready", "bug"],
                            },
                        },
                        {
                            "key": "APP-2",
                            "fields": {
                                "summary": "Missing label",
                                "description": "Should skip.",
                                "status": {"name": "To Do"},
                                "priority": {"name": "Low"},
                                "labels": ["bug"],
                            },
                        },
                    ],
                },
                {
                    "startAt": 2,
                    "maxResults": 2,
                    "total": 4,
                    "issues": [
                        {
                            "key": "APP-3",
                            "fields": {
                                "summary": "Already claimed",
                                "description": "Skip claimed.",
                                "status": {"name": "In Progress"},
                                "priority": {"name": "Medium"},
                                "labels": ["ready", "jeeves-in-progress"],
                            },
                        },
                        {
                            "key": "APP-4",
                            "fields": {
                                "summary": "Eligible second",
                                "description": None,
                                "status": {"name": "Backlog"},
                                "priority": None,
                                "labels": ["ready"],
                            },
                        },
                    ],
                },
            ],
        }
    )

    provider = make_jira_provider(transport)

    issues = provider.fetch_issues()

    assert [issue.key for issue in issues] == ["APP-1", "APP-4"]
    assert issues[0].identity == "jira:https://jira.example.com:APP-1"
    assert issues[1].identity == "jira:https://jira.example.com:APP-4"
    materialized = provider.materialize_issue(issues[0])
    assert "# Issue APP-1: Eligible first" in materialized
    assert "- **Status**: To Do" in materialized
    assert "- **Priority**: High" in materialized
    assert "- **URL**: https://jira.example.com/browse/APP-1" in materialized
    assert "- **Labels**: `ready`, `bug`" in materialized
    assert "Investigate root cause." in materialized
    assert "Define acceptance criteria locally before implementation." in materialized


def test_jira_provider_materializes_missing_description_with_synthetic_acceptance(
) -> None:
    transport = FakeJiraTransport({})
    provider = make_jira_provider(transport)
    issue = provider.get_issue  # keep type-checker happy about provider construction
    del issue

    materialized = provider.materialize_issue(
        next(
            iter(
                [
                    provider._issue_from_api(
                        {
                            "key": "APP-9",
                            "fields": {
                                "summary": "No description",
                                "description": None,
                                "status": {"name": "To Do"},
                                "priority": None,
                                "labels": ["ready"],
                            },
                        }
                    )
                ]
            )
        )
    )

    assert "No description provided." in materialized
    assert "Define acceptance criteria locally before implementation." in materialized


def test_jira_provider_materializes_structured_description_and_reuses_checklist(
) -> None:
    transport = FakeJiraTransport({})
    provider = make_jira_provider(transport)
    issue = provider._issue_from_api(
        {
            "key": "APP-7",
            "fields": {
                "summary": "ADF description",
                "description": {
                    "type": "doc",
                    "content": [
                        {
                            "type": "heading",
                            "attrs": {"level": 2},
                            "content": [{"type": "text", "text": "Context"}],
                        },
                        {
                            "type": "paragraph",
                            "content": [
                                {"type": "text", "text": "User cannot save draft."}
                            ],
                        },
                        {
                            "type": "taskList",
                            "content": [
                                {
                                    "type": "taskItem",
                                    "attrs": {"state": "TODO"},
                                    "content": [
                                        {
                                            "type": "paragraph",
                                            "content": [
                                                {
                                                    "type": "text",
                                                    "text": (
                                                        "Keep existing checklist "
                                                        "item"
                                                    ),
                                                }
                                            ],
                                        }
                                    ],
                                },
                                {
                                    "type": "taskItem",
                                    "attrs": {"state": "DONE"},
                                    "content": [
                                        {
                                            "type": "paragraph",
                                            "content": [
                                                {
                                                    "type": "text",
                                                    "text": (
                                                        "Verify completed "
                                                        "checklist item"
                                                    ),
                                                }
                                            ],
                                        }
                                    ],
                                },
                            ],
                        },
                        {
                            "type": "paragraph",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "- [ ] Save draft works after refresh",
                                }
                            ],
                        },
                    ],
                },
                "status": {"name": "Selected"},
                "priority": {"name": "Highest"},
                "labels": ["ready", "ux"],
            },
        }
    )

    materialized = provider.materialize_issue(issue)

    assert "## Context" in materialized
    assert "User cannot save draft." in materialized
    assert "  - [ ] Keep existing checklist item" in materialized
    assert "  - [x] Verify completed checklist item" in materialized
    assert "  - [ ] Save draft works after refresh" in materialized
    assert (
        "Define acceptance criteria locally before implementation."
        not in materialized
    )


def test_jira_provider_claim_adds_only_claim_label() -> None:
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/2/issue/APP-1"): [
                {
                    "key": "APP-1",
                    "fields": {
                        "summary": "Eligible",
                        "description": "Text",
                        "status": {"name": "To Do"},
                        "priority": {"name": "High"},
                        "labels": ["ready"],
                    },
                },
                {
                    "key": "APP-1",
                    "fields": {
                        "summary": "Eligible",
                        "description": "Text",
                        "status": {"name": "To Do"},
                        "priority": {"name": "High"},
                        "labels": ["ready"],
                    },
                },
            ],
            ("PUT", "rest/api/2/issue/APP-1"): {},
        }
    )
    provider = make_jira_provider(transport)
    issue = provider.get_issue("APP-1")

    provider.claim_issue(issue)

    assert transport.calls[-1] == (
        "PUT",
        "rest/api/2/issue/APP-1",
        {"update": {"labels": [{"add": "jeeves-in-progress"}]}},
    )


def test_jira_provider_completion_removes_claim_and_adds_done() -> None:
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/2/issue/APP-1"): {
                "key": "APP-1",
                "fields": {
                    "summary": "Claimed",
                    "description": "Text",
                    "status": {"name": "Done"},
                    "priority": {"name": "High"},
                    "labels": ["ready", "jeeves-in-progress"],
                },
            },
            ("PUT", "rest/api/2/issue/APP-1"): {},
        }
    )
    provider = make_jira_provider(transport)
    issue = provider._issue_from_api(
        {
            "key": "APP-1",
            "fields": {
                "summary": "Claimed",
                "description": "Text",
                "status": {"name": "Done"},
                "priority": {"name": "High"},
                "labels": ["ready", "jeeves-in-progress"],
            },
        }
    )

    provider.complete_issue(issue)

    assert transport.calls == [
        (
            "GET",
            "rest/api/2/issue/APP-1",
            {"fields": "summary,description,status,priority,labels"},
        ),
        (
            "PUT",
            "rest/api/2/issue/APP-1",
            {
                "update": {
                    "labels": [
                        {"remove": "jeeves-in-progress"},
                        {"add": "jeeves-done"},
                    ]
                }
            },
        )
    ]


def test_jira_provider_completion_refreshes_remote_labels_before_updating() -> None:
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/2/issue/APP-1"): {
                "key": "APP-1",
                "fields": {
                    "summary": "Claimed remotely",
                    "description": "Text",
                    "status": {"name": "Done"},
                    "priority": {"name": "High"},
                    "labels": ["ready", "jeeves-in-progress"],
                },
            },
            ("PUT", "rest/api/2/issue/APP-1"): {},
        }
    )
    provider = make_jira_provider(transport)
    stale_issue = provider._issue_from_api(
        {
            "key": "APP-1",
            "fields": {
                "summary": "Claimed remotely",
                "description": "Text",
                "status": {"name": "Done"},
                "priority": {"name": "High"},
                "labels": ["ready"],
            },
        }
    )

    provider.complete_issue(stale_issue)

    assert transport.calls[-1] == (
        "PUT",
        "rest/api/2/issue/APP-1",
        {
            "update": {
                "labels": [
                    {"remove": "jeeves-in-progress"},
                    {"add": "jeeves-done"},
                ]
            }
        },
    )


def test_jira_provider_surfaces_search_and_label_update_errors() -> None:
    search_error = JiraTransportError(
        "JIRA request failed",
        method="GET",
        url="https://jira.example.com/rest/api/2/search",
        status_code=401,
    )
    update_error = JiraTransportError(
        "JIRA request failed",
        method="PUT",
        url="https://jira.example.com/rest/api/2/issue/APP-1",
        status_code=409,
    )
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/3/search"): JiraTransportError(
                "JIRA request failed",
                method="GET",
                url="https://jira.example.com/rest/api/3/search",
                status_code=404,
            ),
            ("GET", "rest/api/2/search"): search_error,
            ("GET", "rest/api/2/issue/APP-1"): {
                "key": "APP-1",
                "fields": {
                    "summary": "Claimed",
                    "description": "Text",
                    "status": {"name": "Done"},
                    "priority": {"name": "High"},
                    "labels": ["ready", "jeeves-in-progress"],
                },
            },
            ("PUT", "rest/api/2/issue/APP-1"): update_error,
        }
    )
    provider = make_jira_provider(transport)

    with pytest.raises(JiraTransportError, match="status 401"):
        provider.fetch_issues()

    issue = provider._issue_from_api(
        {
            "key": "APP-1",
            "fields": {
                "summary": "Claimed",
                "description": "Text",
                "status": {"name": "Done"},
                "priority": {"name": "High"},
                "labels": ["ready", "jeeves-in-progress"],
            },
        }
    )
    with pytest.raises(JiraTransportError, match="status 409"):
        provider.complete_issue(issue)


def test_jira_auth_supports_bearer_or_email_token_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JIRA_BEARER_TOKEN", "bearer-secret")
    auth = JiraAuth.from_env()
    assert auth.headers() == {"Authorization": "Bearer bearer-secret"}

    monkeypatch.delenv("JIRA_BEARER_TOKEN")
    monkeypatch.setenv("JIRA_EMAIL", "bot@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "token-secret")
    auth = JiraAuth.from_env()
    assert auth.headers()["Authorization"].startswith("Basic ")


def test_jira_auth_requires_explicit_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JIRA_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)

    with pytest.raises(
        ValueError,
        match="JIRA auth requires bearer token or JIRA email plus API token",
    ):
        JiraAuth.from_env()
