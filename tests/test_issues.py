from __future__ import annotations

import asyncio
import socket
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from jeeves_core.core.config import (
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JiraIssueSourceConfig,
)
from jeeves_core.execution.acceptance_mcp import (
    LocalHttpMcpRuntime,
    ManifestAcceptanceStateService,
    build_acceptance_mcp_server,
)
from jeeves_core.issues.tracker import (
    ISSUE_WORKFILE_DIRECTORY,
    RESULTS_BLOCK_END,
    RESULTS_BLOCK_START,
    SYNTHETIC_ACCEPTANCE_TEXT,
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    CompletionPublication,
    IssueRef,
    active_acceptance_criteria_items,
    bootstrap_acceptance_criteria_records,
    ensure_local_issue_file_acceptance,
    extract_issue_by_title,
    extract_next_issue,
    issue_heading_native_id,
    issue_source_description,
    local_issue_ref,
    local_markdown_issue_provider,
    manifest_acceptance_criteria_records,
    materialize_remote_issue_work_context,
    parse_issue_sections,
    parse_issue_sections_text,
    publish_local_issue_result,
    reconcile_acceptance_criteria_records,
    remote_issue_matches_labels,
    synthesize_issue_document_acceptance,
    update_issue_results_block,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.providers.forgejo import ForgejoIssueProvider
from jeeves_core.providers.github import (
    SYNTHETIC_ACCEPTANCE_CRITERION,
    GitHubIssueProvider,
)
from jeeves_core.providers.http import (
    JsonResponse,
    ProviderHttpError,
    build_provider_url,
)
from jeeves_core.providers.jira import (
    JiraAuth,
    JiraIssueProvider,
    JiraProviderConfig,
)
from jeeves_core.providers.selection import find_next_issue, planned_issue_snapshot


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


def test_acceptance_mcp_tools_mutate_persisted_manifest_state(tmp_path: Path) -> None:
    issue_file = write_issue_file(
        tmp_path / "106-issue.md",
        """
        # Issue 106: Expose acceptance state
        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Ship HTTP MCP server
          - [ ] Keep updates persisted in harness state
        """,
    )
    original_issue_text = issue_file.read_text(encoding="utf-8")
    parsed_issue = parse_issue_sections(issue_file)[0]
    records = bootstrap_acceptance_criteria_records(
        parsed_issue.acceptance_criteria_items,
        origin="issue_markdown",
        issue_status=parsed_issue.status,
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Expose acceptance state",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-106-http-mcp",
        selected_commit="abc123",
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_records=records,
        acceptance_issue_status=parsed_issue.status,
    )
    server = build_acceptance_mcp_server(
        ManifestAcceptanceStateService(manifest, issue_index)
    )

    async def exercise_tools() -> None:
        def structured_content(result: object) -> object:
            return cast(Any, result).structured_content

        tools = await server.list_tools()
        assert {tool.name for tool in tools} == {
            "list",
            "add",
            "complete",
            "reopen",
            "drop",
            "summary",
        }

        added = await server.call_tool(
            "add",
            {"text": "[Review note] Keep tool responses compact"},
        )
        assert structured_content(added) == {
            "id": "ac-0003",
            "text": "[Review note] Keep tool responses compact",
            "checked": False,
            "kind": "review_note",
            "state": "active",
        }

        completed = await server.call_tool("complete", {"criterion_id": "ac-0001"})
        assert structured_content(completed) == {
            "id": "ac-0001",
            "text": "Ship HTTP MCP server",
            "checked": True,
            "kind": "implementation",
            "state": "active",
        }

        reopened = await server.call_tool("reopen", {"criterion_id": "ac-0001"})
        assert structured_content(reopened) == {
            "id": "ac-0001",
            "text": "Ship HTTP MCP server",
            "checked": False,
            "kind": "implementation",
            "state": "active",
        }

        dropped = await server.call_tool("drop", {"criterion_id": "ac-0002"})
        assert structured_content(dropped) == {
            "id": "ac-0002",
            "text": "Keep updates persisted in harness state",
            "checked": False,
            "kind": "implementation",
            "state": "dropped",
        }

        listed = await server.call_tool("list", {})
        assert structured_content(listed) == {
            "items": [
                {
                    "id": "ac-0001",
                    "text": "Ship HTTP MCP server",
                    "checked": False,
                    "kind": "implementation",
                    "state": "active",
                },
                {
                    "id": "ac-0002",
                    "text": "Keep updates persisted in harness state",
                    "checked": False,
                    "kind": "implementation",
                    "state": "dropped",
                },
                {
                    "id": "ac-0003",
                    "text": "[Review note] Keep tool responses compact",
                    "checked": False,
                    "kind": "review_note",
                    "state": "active",
                },
            ]
        }

        summary = await server.call_tool("summary", {})
        assert structured_content(summary) == {
            "total": 2,
            "completed": 0,
            "open": 2,
            "dropped": 1,
            "review_notes": 1,
        }

    asyncio.run(exercise_tools())

    assert issue_file.read_text(encoding="utf-8") == original_issue_text
    assert [record.id for record in manifest.issue_acceptance_records(issue_index)] == [
        "ac-0001",
        "ac-0002",
        "ac-0003",
    ]

    manifest.record_issue_acceptance_criteria(
        issue_index,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )

    assert manifest.issue_acceptance_records(issue_index) == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Ship HTTP MCP server",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Keep updates persisted in harness state",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="[Review note] Keep tool responses compact",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="active",
        ),
    )


def test_local_http_mcp_runtime_starts_on_localhost(tmp_path: Path) -> None:
    issue_file = write_issue_file(
        tmp_path / "106-runtime.md",
        """
        # Issue 106: Runtime test
        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Start localhost runtime
        """,
    )
    parsed_issue = parse_issue_sections(issue_file)[0]
    records = bootstrap_acceptance_criteria_records(
        parsed_issue.acceptance_criteria_items,
        origin="issue_markdown",
        issue_status=parsed_issue.status,
    )
    artifact_dir = tmp_path / "runtime-artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Runtime test",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-106-http-mcp",
        selected_commit="abc123",
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_records=records,
        acceptance_issue_status=parsed_issue.status,
    )
    runtime = LocalHttpMcpRuntime(
        build_acceptance_mcp_server(
            ManifestAcceptanceStateService(manifest, issue_index)
        )
    )

    try:
        runtime.start()
        assert runtime.url is not None
        assert runtime.url.startswith("http://127.0.0.1:")
        with socket.create_connection(("127.0.0.1", runtime.port), timeout=1):
            pass
    finally:
        runtime.stop()
    assert runtime.url is None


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


def test_bootstrap_acceptance_records_preserves_ids_origin_and_kind() -> None:
    records = bootstrap_acceptance_criteria_records(
        (
            AcceptanceCriterionItem(text="Ship feature", checked=False),
            AcceptanceCriterionItem(text="[Review note] Follow-up fix", checked=True),
        ),
        origin="provider_materialized",
        issue_status="Open",
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Ship feature",
            checked=False,
            kind="implementation",
            origin="provider_materialized",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="[Review note] Follow-up fix",
            checked=True,
            kind="review_note",
            origin="provider_materialized",
            state="active",
        ),
    )


def test_reconcile_acceptance_records_keeps_ids_and_marks_dropped_items() -> None:
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Original task",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Remove me",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (
            AcceptanceCriterionItem(text="Original task", checked=True),
            AcceptanceCriterionItem(text="[Review note] Add note", checked=False),
        ),
        issue_status="Closed",
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Original task",
            checked=True,
            kind="closeout",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="[Review note] Add note",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Remove me",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
    )
    assert active_acceptance_criteria_items(records) == (
        AcceptanceCriterionItem(text="Original task", checked=True),
        AcceptanceCriterionItem(text="[Review note] Add note", checked=False),
    )


def test_reconcile_acceptance_records_preserves_persisted_state_for_unchanged_items() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Original task",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Dropped task",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="[Review note] Keep fix",
            checked=False,
            kind="review_note",
            origin="model_update",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (
            AcceptanceCriterionItem(text="Original task", checked=False),
            AcceptanceCriterionItem(text="Dropped task", checked=False),
        ),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Original task", checked=False),
            AcceptanceCriterionItem(text="Dropped task", checked=False),
        ),
    )

    assert records == existing


def test_reconcile_acceptance_records_removes_manifest_only_records_deleted_in_markdown() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Original task",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Dropped task",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="[Review note] Remove stale fix",
            checked=False,
            kind="review_note",
            origin="model_update",
        ),
        AcceptanceCriterionRecord(
            id="ac-0004",
            text="[Review note] Keep unrelated fix",
            checked=False,
            kind="review_note",
            origin="model_update",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (AcceptanceCriterionItem(text="Original task", checked=False),),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Original task", checked=False),
            AcceptanceCriterionItem(text="Dropped task", checked=False),
            AcceptanceCriterionItem(
                text="[Review note] Remove stale fix", checked=False
            ),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Original task",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0004",
            text="[Review note] Keep unrelated fix",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="active",
        ),
    )


def test_reconcile_acceptance_records_prefers_source_backed_duplicate_for_deletion() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="review_note",
            origin="model_update",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="Keep task",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (AcceptanceCriterionItem(text="Keep task", checked=False),),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Shared text", checked=False),
            AcceptanceCriterionItem(text="Keep task", checked=False),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="Keep task",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="model_update",
            state="active",
        ),
    )


def test_reconcile_acceptance_records_prefers_active_duplicate_when_count_shrinks() -> (
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (AcceptanceCriterionItem(text="Shared text", checked=False),),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Shared text", checked=False),
            AcceptanceCriterionItem(text="Shared text", checked=False),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
    )


def test_reconcile_acceptance_records_prefers_matching_checked_duplicate_on_collapse() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (AcceptanceCriterionItem(text="Shared text", checked=False),),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Shared text", checked=True),
            AcceptanceCriterionItem(text="Shared text", checked=False),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
    )


def test_reconcile_acceptance_records_prefers_active_duplicates_when_count_stays_same() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (
            AcceptanceCriterionItem(text="Shared text", checked=False),
            AcceptanceCriterionItem(text="Shared text", checked=True),
        ),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Shared text", checked=True),
            AcceptanceCriterionItem(text="Shared text", checked=False),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=True,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0003",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
    )


def test_reconcile_acceptance_records_reactivates_all_dropped_same_count_duplicates() -> (  # noqa: E501
    None
):
    existing = (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="dropped",
        ),
    )

    records = reconcile_acceptance_criteria_records(
        existing,
        (
            AcceptanceCriterionItem(text="Shared text", checked=False),
            AcceptanceCriterionItem(text="Shared text", checked=False),
        ),
        issue_status="Open",
        previous_source_items=(
            AcceptanceCriterionItem(text="Shared text", checked=False),
            AcceptanceCriterionItem(text="Shared text", checked=False),
        ),
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Shared text",
            checked=False,
            kind="implementation",
            origin="issue_markdown",
            state="active",
        ),
    )


def test_manifest_acceptance_records_falls_back_to_legacy_items() -> None:
    records = manifest_acceptance_criteria_records(
        None,
        compatibility_items=[{"text": "Legacy item", "checked": False}],
        issue_provider_type="local",
        issue_status="Open",
    )

    assert records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Legacy item",
            checked=False,
            kind="implementation",
            origin="legacy_manifest",
            state="active",
        ),
    )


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
    assert first_context.selected_issue_text is not None
    assert SYNTHETIC_ACCEPTANCE_TEXT in first_context.selected_issue_text
    assert issue_text == textwrap.dedent(
        """
        # Issue 91: Remote missing acceptance

        - **Status**: Open
        - **Problem**: Remote issue body stays read-only.
        """
    ).lstrip("\n")
    assert (
        first_context.workfile_path.read_text(encoding="utf-8").count(
            SYNTHETIC_ACCEPTANCE_TEXT
        )
        == 1
    )


def test_synthesize_issue_document_acceptance_keeps_existing_section_and_preamble() -> (
    None
):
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


def test_update_issue_results_block_replaces_managed_result_and_keeps_human_notes() -> (
    None
):
    updated = update_issue_results_block(
        textwrap.dedent(
            """
            # Issue 1: Publish local result

            - **Status**: Open
            - **Results**:
              Human note stays.
              <!-- jeeves:completion-report:start -->
              Old managed text.
              <!-- jeeves:completion-report:end -->
            - **Acceptance criteria**:
              - [ ] Ship it
            """
        ).lstrip("\n"),
        issue_heading="# Issue 1: Publish local result",
        managed_result=(
            "<!-- jeeves:completion-report task=abc123 -->\nNew managed text."
        ),
    )

    assert "Human note stays." in updated
    assert "Old managed text." not in updated
    assert "New managed text." in updated
    assert updated.count(RESULTS_BLOCK_START) == 1
    assert updated.count(RESULTS_BLOCK_END) == 1


def test_publish_local_issue_result_adds_managed_results_block_once(
    tmp_path: Path,
) -> None:
    issue_file = write_issue_file(
        tmp_path / "104-local.md",
        """
        # Issue 104: Local publication

        - **Status**: Open
        - **Results**: Human summary.
        - **Acceptance criteria**:
          - [ ] Publish summary
        """,
    )
    publication = CompletionPublication(
        task_key="abc123",
        implementation_commit="abc123",
        quality_gates="pytest",
        assumptions="none",
        follow_up="none",
        review_findings="none",
        review_notes="none",
    )

    publish_local_issue_result(
        issue_file,
        issue_heading="# Issue 104: Local publication",
        publication=publication,
    )
    publish_local_issue_result(
        issue_file,
        issue_heading="# Issue 104: Local publication",
        publication=publication,
    )

    updated = issue_file.read_text(encoding="utf-8")
    assert "Human summary." in updated
    assert "Implementation commit: `abc123`" in updated
    assert updated.count(RESULTS_BLOCK_START) == 1
    assert updated.count(RESULTS_BLOCK_END) == 1


def test_find_next_issue_skips_completed_local_issue_with_published_result(
    tmp_path: Path,
) -> None:
    issue_file = write_issue_file(
        tmp_path / "104-local.md",
        """
        # Issue 104: Local publication

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Publish summary
        """,
    )
    publish_local_issue_result(
        issue_file,
        issue_heading="# Issue 104: Local publication",
        publication=CompletionPublication(
            task_key="abc123",
            implementation_commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
            review_findings="none",
            review_notes="none",
        ),
    )

    assert find_next_issue(IssueSourceConfig(issue_file, None)) is None
    assert planned_issue_snapshot(IssueSourceConfig(issue_file, None)) == ()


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


class FakeGitHubTransport:
    def __init__(self, responses: dict[tuple[str, str], object]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str, object | None]] = []

    def get_json(
        self,
        *path_segments: str,
        query: dict[str, object] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("GET", path_segments, query=query)

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("POST", path_segments, body=body)

    def delete_json(
        self,
        *path_segments: str,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("DELETE", path_segments)

    def _json_response(
        self,
        method: str,
        path_segments: tuple[str, ...],
        *,
        query: dict[str, object] | None = None,
        body: object | None = None,
    ) -> JsonResponse:
        url = build_provider_url("https://api.github.test", *path_segments, query=query)
        path = url.removeprefix("https://api.github.test")
        key = (method, path)
        self.calls.append((method, path, body))
        return JsonResponse(
            status_code=200,
            url=url,
            headers={},
            data=self._responses[key],
        )


class FakeForgejoTransport:
    def __init__(
        self,
        responses: dict[
            tuple[str, str],
            JsonResponse | list[JsonResponse] | object | list[object],
        ],
    ) -> None:
        self._responses: dict[tuple[str, str], list[JsonResponse]] = {}
        for key, value in responses.items():
            if (
                isinstance(value, list)
                and value
                and all(isinstance(item, JsonResponse) for item in value)
            ):
                self._responses[key] = [
                    item for item in value if isinstance(item, JsonResponse)
                ]
                continue
            item = value if not isinstance(value, JsonResponse) else value
            response = (
                item
                if isinstance(item, JsonResponse)
                else JsonResponse(status_code=200, url="", headers={}, data=item)
            )
            self._responses[key] = [response]
        self.calls: list[tuple[str, str, object | None]] = []

    def get_json(
        self,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("GET", path_segments, query=query)

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("POST", path_segments, body=body)

    def delete_json(
        self,
        *path_segments: str,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        return self._json_response("DELETE", path_segments)

    def _json_response(
        self,
        method: str,
        path_segments: tuple[str, ...],
        *,
        query: Mapping[str, object] | None = None,
        body: object | None = None,
    ) -> JsonResponse:
        url = build_provider_url(
            "https://forgejo.example.com/api/v1",
            *path_segments,
            query=query,
        )
        path = url.removeprefix("https://forgejo.example.com/api/v1")
        key = (method, path)
        self.calls.append((method, path, query if query is not None else body))
        if key not in self._responses or not self._responses[key]:
            raise AssertionError(f"unexpected Forgejo call: {method} {path}")
        response = self._responses[key].pop(0)
        return JsonResponse(
            status_code=response.status_code,
            url=url,
            headers=response.headers,
            data=response.data,
        )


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
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
            claim_label="claimed",
            done_label="done",
        ),
    )

    provider = GitHubIssueProvider(config, transport=transport)
    issues = provider.list_open_issues()

    assert [issue.number for issue in issues] == [101]
    assert issues[0].issue_ref.provider_source == "acme/widgets"
    assert issues[0].issue_ref.native_issue_id == "101"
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
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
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
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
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
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
            claim_label="claimed",
            done_label="done",
        ),
    )
    provider = GitHubIssueProvider(config, transport=transport)
    done_ref = provider.list_open_issues()[0].issue_ref

    provider.claim(done_ref)
    provider.complete(
        done_ref.__class__(
            provider_name="github",
            provider_source="acme/widgets",
            native_issue_id="302",
            stable_key="acme/widgets#302",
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
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.ProviderHttpClient", lambda **_kwargs: transport
    )

    selection = find_next_issue(config)
    planned = planned_issue_snapshot(config)

    assert selection is not None
    assert selection.issue_ref is not None
    assert selection.issue_ref.provider_name == "github"
    assert selection.issue_ref.provider_source == "acme/widgets"
    assert selection.issue_ref.native_issue_id == "401"
    assert planned[0].heading == "# Issue acme/widgets#401: Ship fix"


def forgejo_issue_payload(
    number: int,
    *,
    title: str = "Ship fix",
    body: str = "",
    labels: tuple[str, ...] = ("ready",),
    include_pull_request: bool = False,
    include_null_pull_request: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": number,
        "index": number,
        "title": title,
        "html_url": f"https://forgejo.example.com/acme/widgets/issues/{number}",
        "state": "open",
        "body": body,
        "labels": [
            {"id": index + 1, "name": label} for index, label in enumerate(labels)
        ],
    }
    if include_pull_request:
        payload["pull_request"] = {
            "html_url": f"https://forgejo.example.com/acme/widgets/pulls/{number}"
        }
    elif include_null_pull_request:
        payload["pull_request"] = None
    return payload


def test_forgejo_provider_lists_eligible_issues_and_materializes_workfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeForgejoTransport(
        {
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready%2Cops&type=issues",
            ): [
                forgejo_issue_payload(
                    101,
                    body=(
                        "- **Acceptance criteria**:\n"
                        "  - [ ] Keep original acceptance criteria\n"
                    ),
                    labels=("bug", "ops", "ready"),
                ),
                forgejo_issue_payload(
                    106,
                    labels=("ops", "ready"),
                    include_null_pull_request=True,
                ),
                forgejo_issue_payload(102, labels=("ready", "ops", "claimed")),
                forgejo_issue_payload(103, labels=("ready", "ops", "done")),
                forgejo_issue_payload(104, labels=("ready",), title="Missing label"),
                forgejo_issue_payload(105, include_pull_request=True),
            ]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready", "ops"),
            claim_label="claimed",
            done_label="done",
        ),
    )

    provider = ForgejoIssueProvider(config, transport=transport)
    issues = provider.list_open_issues()

    assert [issue.number for issue in issues] == [101, 106]
    assert (
        issues[0].issue_ref.provider_source
        == "https://forgejo.example.com/acme/widgets"
    )
    assert issues[0].issue_ref.native_issue_id == "101"
    assert issues[0].display_ref == "forgejo.example.com/acme/widgets#101"
    assert provider.issue_file(issues[0]) == (
        tmp_path
        / ".jeeves"
        / "forgejo-issues"
        / "forgejo.example.com"
        / "acme"
        / "widgets"
        / "101.md"
    )
    text = provider.materialized_issue_text(issues[0])
    assert "# Issue forgejo.example.com/acme/widgets#101: Ship fix" in text
    assert "- **Source**: Forgejo" in text
    assert "- **URL**: https://forgejo.example.com/acme/widgets/issues/101" in text
    assert "- **Labels**: bug, ops, ready" in text
    assert "## Source issue body" in text
    assert "Keep original acceptance criteria" in text


def test_forgejo_provider_synthesizes_acceptance_when_body_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeForgejoTransport(
        {
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
            ): [forgejo_issue_payload(201)]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
    )

    issue = ForgejoIssueProvider(config, transport=transport).list_open_issues()[0]
    text = ForgejoIssueProvider(config, transport=transport).materialized_issue_text(
        issue
    )
    section = parse_issue_sections_text(text)[0]

    assert section.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text=SYNTHETIC_ACCEPTANCE_CRITERION,
            checked=False,
        ),
    )


def test_forgejo_provider_handles_pagination_via_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    first_page = [forgejo_issue_payload(number) for number in range(1, 101)]
    second_page = [forgejo_issue_payload(101)]
    transport = FakeForgejoTransport(
        {
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
            ): JsonResponse(
                status_code=200,
                url="",
                headers={"x-next-page": "2"},
                data=first_page,
            ),
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=2&labels=ready&type=issues",
            ): JsonResponse(
                status_code=200,
                url="",
                headers={"x-next-page": ""},
                data=second_page,
            ),
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
    )

    issues = ForgejoIssueProvider(config, transport=transport).list_open_issues()

    assert len(issues) == 101
    assert [call[1] for call in transport.calls] == [
        "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
        "/repos/acme/widgets/issues?state=open&limit=100&page=2&labels=ready&type=issues",
    ]


def test_forgejo_provider_claim_and_complete_only_mutate_claim_done_labels() -> None:
    transport = FakeForgejoTransport(
        {
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
            ): [forgejo_issue_payload(301, labels=("ready",))],
            ("GET", "/repos/acme/widgets/issues/301"): forgejo_issue_payload(
                301,
                labels=("ready",),
            ),
            (
                "GET",
                "/repos/acme/widgets/labels?limit=100&page=1",
            ): [
                {"id": 7, "name": "claimed"},
                {"id": 9, "name": "done"},
                {"id": 11, "name": "ready"},
            ],
            ("POST", "/repos/acme/widgets/issues/301/labels"): {"ok": True},
            ("GET", "/repos/acme/widgets/issues/302"): forgejo_issue_payload(
                302,
                labels=("ready", "claimed"),
            ),
            ("POST", "/repos/acme/widgets/issues/302/labels"): {"ok": True},
            ("DELETE", "/repos/acme/widgets/issues/302/labels/7"): None,
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready",),
            claim_label="claimed",
            done_label="done",
        ),
    )
    provider = ForgejoIssueProvider(config, transport=transport)
    issue_ref = provider.list_open_issues()[0].issue_ref

    provider.claim(issue_ref)
    provider.complete(
        issue_ref.__class__(
            provider_name="forgejo",
            provider_source="https://forgejo.example.com/acme/widgets",
            native_issue_id="302",
            stable_key="https://forgejo.example.com/acme/widgets#302",
            display_ref="forgejo.example.com/acme/widgets#302",
        )
    )

    assert transport.calls == [
        (
            "GET",
            "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
            {
                "state": "open",
                "limit": 100,
                "page": 1,
                "labels": "ready",
                "type": "issues",
            },
        ),
        ("GET", "/repos/acme/widgets/issues/301", None),
        (
            "GET",
            "/repos/acme/widgets/labels?limit=100&page=1",
            {"limit": 100, "page": 1},
        ),
        ("POST", "/repos/acme/widgets/issues/301/labels", {"labels": [7]}),
        ("GET", "/repos/acme/widgets/issues/302", None),
        ("POST", "/repos/acme/widgets/issues/302/labels", {"labels": [9]}),
        ("DELETE", "/repos/acme/widgets/issues/302/labels/7", None),
    ]


def test_forgejo_issue_source_selection_uses_provider_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    transport = FakeForgejoTransport(
        {
            (
                "GET",
                "/repos/acme/widgets/issues?state=open&limit=100&page=1&labels=ready&type=issues",
            ): [
                JsonResponse(
                    status_code=200,
                    url="",
                    headers={},
                    data=[forgejo_issue_payload(401, include_null_pull_request=True)],
                ),
                JsonResponse(
                    status_code=200,
                    url="",
                    headers={},
                    data=[forgejo_issue_payload(401, include_null_pull_request=True)],
                ),
            ]
        }
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.forgejo.ProviderHttpClient", lambda **_kwargs: transport
    )

    selection = find_next_issue(config)
    planned = planned_issue_snapshot(config)

    assert selection is not None
    assert selection.issue_ref is not None
    assert selection.issue_ref.provider_name == "forgejo"
    assert (
        selection.issue_ref.provider_source
        == "https://forgejo.example.com/acme/widgets"
    )
    assert selection.issue_ref.native_issue_id == "401"
    assert (
        planned[0].heading == "# Issue forgejo.example.com/acme/widgets#401: Ship fix"
    )


class FakeJiraTransport:
    def __init__(self, responses: dict[tuple[str, str], list[object] | object]) -> None:
        self._responses: dict[tuple[str, str], list[object]] = {}
        for key, value in responses.items():
            if isinstance(value, list):
                self._responses[key] = list(value)
            else:
                self._responses[key] = [value]
        self.calls: list[tuple[str, str, object | None]] = []

    def get_json(
        self,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del headers, bearer_token, require_auth
        return self._json_response("GET", path_segments, query=query)

    def put_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del query, headers, bearer_token, require_auth
        return self._json_response("PUT", path_segments, body=body)

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del query, headers, bearer_token, require_auth
        return self._json_response("POST", path_segments, body=body)

    def _json_response(
        self,
        method: str,
        path_segments: tuple[str, ...],
        *,
        query: Mapping[str, object] | None = None,
        body: object | None = None,
    ) -> JsonResponse:
        path = "/".join(path_segments)
        self.calls.append((method, path, query if query is not None else body))
        key = (method, path)
        if key not in self._responses or not self._responses[key]:
            raise AssertionError(f"unexpected JIRA call: {method} {path}")
        result = self._responses[key].pop(0)
        if isinstance(result, Exception):
            raise result
        url = build_provider_url(
            "https://jira.example.com", *path_segments, query=query
        )
        return JsonResponse(status_code=200, url=url, headers={}, data=result)


def jira_http_error(method: str, path: str, status_code: int) -> ProviderHttpError:
    return ProviderHttpError(
        classification="request_failed",
        message=f"JIRA request failed with HTTP {status_code}",
        method=method,
        url=f"https://jira.example.com/{path}",
        status_code=status_code,
    )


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
        auth=JiraAuth(bearer_token="test-token"),
    )


def test_jira_provider_fetches_paginated_eligible_issues_plain_text() -> None:
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/3/search"): [
                jira_http_error("GET", "rest/api/3/search", 404),
                jira_http_error("GET", "rest/api/3/search", 404),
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
    assert "- **Labels**: ready, bug" in materialized
    assert "Investigate root cause." in materialized
    assert "Define acceptance criteria locally before implementation." in materialized


def test_jira_provider_materializes_missing_description_with_synthetic_acceptance() -> (
    None
):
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


def test_jira_provider_materializes_structured_description_and_reuses_checklist() -> (
    None
):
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
                                                        "Keep existing checklist item"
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
        "Define acceptance criteria locally before implementation." not in materialized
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
        ),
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
    search_error = jira_http_error("GET", "rest/api/2/search", 401)
    update_error = jira_http_error("PUT", "rest/api/2/issue/APP-1", 409)
    transport = FakeJiraTransport(
        {
            ("GET", "rest/api/3/search"): jira_http_error(
                "GET", "rest/api/3/search", 404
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

    with pytest.raises(ProviderHttpError, match="JIRA request failed"):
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
    with pytest.raises(ProviderHttpError, match="JIRA request failed"):
        provider.complete_issue(issue)


def test_jira_issue_source_selection_uses_provider_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JIRA_BEARER_TOKEN", "test-token")
    search_payload = {
        "startAt": 0,
        "maxResults": 2,
        "total": 1,
        "issues": [
            {
                "key": "APP-401",
                "fields": {
                    "summary": "Ship Jira fix",
                    "description": "Investigate Jira behavior.",
                    "status": {"name": "To Do"},
                    "priority": {"name": "High"},
                    "labels": ["ready"],
                },
            }
        ],
    }
    transport = FakeJiraTransport(
        {("GET", "rest/api/3/search"): [search_payload, search_payload]}
    )
    config = IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url="https://jira.example.com/",
            jql="project = APP",
            eligibility_labels=("ready",),
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.jira.ProviderHttpClient", lambda **_kwargs: transport
    )

    selection = find_next_issue(config)
    planned = planned_issue_snapshot(config)

    assert selection is not None
    assert selection.issue_ref is not None
    assert selection.issue_ref.provider_name == "jira"
    assert selection.issue_ref.provider_source == "https://jira.example.com"
    assert selection.issue_ref.native_issue_id == "APP-401"
    assert selection.source_url == "https://jira.example.com/browse/APP-401"
    assert selection.work_context is not None
    assert selection.work_context.mode == "remote"
    assert selection.issue_file == (
        tmp_path / ".jeeves" / "jira-issues" / "jira.example.com" / "APP-401.md"
    )
    assert planned[0].heading == "# Issue APP-401: Ship Jira fix"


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
