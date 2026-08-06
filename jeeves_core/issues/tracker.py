"""Compatibility exports for issue-domain modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.acceptance import (
    TERMINAL_ISSUE_STATUSES,
    AcceptanceCriteriaSummary,
    AcceptanceCriterionItem,
    AcceptanceCriterionKind,
    AcceptanceCriterionOrigin,
    AcceptanceCriterionRecord,
    AcceptanceCriterionState,
    acceptance_criteria_items_from_mapping_list,
    acceptance_criteria_records_from_mapping_list,
    acceptance_origin_for_provider_type,
    active_acceptance_criteria_items,
    add_acceptance_criterion_record,
    bootstrap_acceptance_criteria_records,
    is_terminal_issue_status,
    manifest_acceptance_criteria_records,
    reconcile_acceptance_criteria_records,
    update_acceptance_criterion_record,
)
from jeeves_core.issues.local_provider import (
    LocalMarkdownIssueProvider,
    build_local_issue_work_context,
    issue_files,
    issue_source_description,
    local_issue_ref,
    local_issue_task,
    local_issue_work_context,
    local_markdown_issue_provider,
)
from jeeves_core.issues.models import (
    NEXT_ISSUE_PRIORITY,
    CompletionPublication,
    IssueClaimResult,
    IssueLifecycle,
    IssueLifecycleError,
    IssueLockSearchResult,
    IssueProvider,
    IssueRef,
    IssueSection,
    IssueSectionFilter,
    IssueSelection,
    IssueTask,
    LocalIssueSectionEntry,
    LocalMarkdownIssueRef,
    PlannedIssueEntry,
    RemoteLabelPolicy,
)
from jeeves_core.issues.parsing import (
    ISSUE_HEADING_PATTERN,
    SYNTHETIC_ACCEPTANCE_LINE,
    SYNTHETIC_ACCEPTANCE_TEXT,
    ensure_local_issue_file_acceptance,
    extract_issue_by_title,
    extract_next_issue,
    find_issue_section_by_display_title,
    find_issue_section_by_heading,
    find_issue_section_by_heading_in_text,
    find_unique_issue_section_by_display_title,
    is_actionable_issue_section,
    is_issue_heading,
    issue_heading_native_id,
    issue_heading_title,
    issue_priority_matches,
    parse_issue_sections,
    parse_issue_sections_text,
    parse_issue_text,
    read_issue_lines,
    synthesize_issue_document_acceptance,
    synthesize_issue_text_acceptance,
)
from jeeves_core.issues.results import (
    RESULTS_BLOCK_END,
    RESULTS_BLOCK_START,
    RESULTS_FIELD_PREFIX,
    completion_publication_marker,
    publish_local_issue_result,
    render_completion_publication,
    update_issue_results_block,
)
from jeeves_core.issues.selection import (
    ISSUE_WORKFILE_DIRECTORY,
    materialize_remote_issue_work_context,
    remote_issue_matches_labels,
)

if TYPE_CHECKING:
    from jeeves_core.core.config import IssueSourceConfig
    from jeeves_core.issues.locks import IssueLockManager, IssueLockOwner
    from jeeves_core.issues.models import (
        IssueSectionFilter,
        IssueSelection,
        PlannedIssueEntry,
    )


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    from jeeves_core.providers.selection import planned_issue_snapshot as provider_impl

    return provider_impl(
        config,
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
    from jeeves_core.providers.selection import find_next_issue as provider_impl

    return provider_impl(config)


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    from jeeves_core.providers.selection import (
        find_next_issue_with_lock as provider_impl,
    )

    return provider_impl(
        config,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    from jeeves_core.providers.selection import (
        find_next_issue_for_planning as provider_impl,
    )

    return provider_impl(
        config,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


__all__ = [
    "AcceptanceCriteriaSummary",
    "AcceptanceCriterionItem",
    "AcceptanceCriterionKind",
    "AcceptanceCriterionOrigin",
    "AcceptanceCriterionRecord",
    "AcceptanceCriterionState",
    "CompletionPublication",
    "ISSUE_HEADING_PATTERN",
    "ISSUE_WORKFILE_DIRECTORY",
    "IssueClaimResult",
    "IssueLifecycle",
    "IssueLifecycleError",
    "IssueLockSearchResult",
    "IssueProvider",
    "IssueRef",
    "IssueSection",
    "IssueSectionFilter",
    "IssueSelection",
    "IssueTask",
    "IssueWorkContext",
    "LocalIssueSectionEntry",
    "LocalMarkdownIssueProvider",
    "LocalMarkdownIssueRef",
    "NEXT_ISSUE_PRIORITY",
    "PlannedIssueEntry",
    "RESULTS_BLOCK_END",
    "RESULTS_BLOCK_START",
    "RESULTS_FIELD_PREFIX",
    "RemoteLabelPolicy",
    "SYNTHETIC_ACCEPTANCE_LINE",
    "SYNTHETIC_ACCEPTANCE_TEXT",
    "TERMINAL_ISSUE_STATUSES",
    "acceptance_criteria_items_from_mapping_list",
    "acceptance_criteria_records_from_mapping_list",
    "acceptance_origin_for_provider_type",
    "active_acceptance_criteria_items",
    "add_acceptance_criterion_record",
    "bootstrap_acceptance_criteria_records",
    "build_local_issue_work_context",
    "completion_publication_marker",
    "ensure_local_issue_file_acceptance",
    "extract_issue_by_title",
    "extract_next_issue",
    "find_issue_section_by_display_title",
    "find_issue_section_by_heading",
    "find_issue_section_by_heading_in_text",
    "find_next_issue",
    "find_next_issue_for_planning",
    "find_next_issue_with_lock",
    "find_unique_issue_section_by_display_title",
    "is_actionable_issue_section",
    "is_issue_heading",
    "is_terminal_issue_status",
    "issue_files",
    "issue_heading_native_id",
    "issue_heading_title",
    "issue_priority_matches",
    "issue_source_description",
    "local_issue_ref",
    "local_issue_task",
    "local_issue_work_context",
    "local_markdown_issue_provider",
    "manifest_acceptance_criteria_records",
    "materialize_remote_issue_work_context",
    "parse_issue_sections",
    "parse_issue_sections_text",
    "parse_issue_text",
    "planned_issue_snapshot",
    "publish_local_issue_result",
    "read_issue_lines",
    "reconcile_acceptance_criteria_records",
    "remote_issue_matches_labels",
    "render_completion_publication",
    "synthesize_issue_document_acceptance",
    "synthesize_issue_text_acceptance",
    "update_acceptance_criterion_record",
    "update_issue_results_block",
]
