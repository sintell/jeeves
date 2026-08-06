from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.conflicts import inspect_issue_conflict
from jeeves_core.issues.identity import IssueProviderRef
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockManager,
    IssueLockOwner,
)
from jeeves_core.issues.markdown import parse_issue_text
from jeeves_core.issues.models import (
    CompletionPublication,
    IssueClaimResult,
    IssueLifecycle,
    IssueRef,
    IssueSection,
    IssueSectionFilter,
    IssueSelection,
    IssueTask,
    PlannedIssueEntry,
)


@dataclass(frozen=True)
class RemoteProviderBinding:
    provider_key: str
    label_prefix: str


def configured_remote_provider(
    config: IssueSourceConfig,
) -> RemoteProviderBinding | None:
    if config.github is not None:
        return RemoteProviderBinding(provider_key="github", label_prefix="GitHub")
    if config.forgejo is not None:
        return RemoteProviderBinding(provider_key="forgejo", label_prefix="Forgejo")
    if config.jira is not None:
        return RemoteProviderBinding(provider_key="jira", label_prefix="JIRA")
    return None


def provider_runtime(provider_key: str) -> tuple[type[Any], type[Any]]:
    module = importlib.import_module(f"jeeves_core.providers.{provider_key}")
    if provider_key == "jira":
        return getattr(module, "JiraIssueProvider"), getattr(module, "JiraIssue")
    if provider_key == "github":
        return getattr(module, "GitHubIssueProvider"), getattr(module, "GitHubIssue")
    return getattr(module, "ForgejoIssueProvider"), getattr(module, "ForgejoIssue")


def remote_issue_lifecycle(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    issue_ref: IssueProviderRef,
) -> IssueLifecycle:
    provider_class, _issue_class = provider_runtime(provider_key)
    issue_unavailable_error = getattr(
        importlib.import_module(f"jeeves_core.providers.{provider_key}"),
        "IssueUnavailableError",
    )

    def claim() -> IssueClaimResult:
        try:
            provider_class(config).claim(issue_ref)
        except issue_unavailable_error as error:
            return IssueClaimResult(status="unavailable", reason=error.message)
        return IssueClaimResult(status="claimed")

    def complete() -> None:
        provider_class(config).complete(issue_ref)

    def publish_result(publication: CompletionPublication) -> None:
        if not config.publish_result_enabled:
            return
        provider_class(config).publish_result(issue_ref, publication)

    return IssueLifecycle(claim=claim, complete=complete, publish_result=publish_result)


def remote_issue_task(
    *,
    issue_ref: IssueProviderRef,
    section: IssueSection,
    labels: tuple[str, ...],
    source_order: int,
    issue_text: str,
    source_url: str,
) -> IssueTask:
    return IssueTask(
        issue_ref=IssueRef.create(
            provider_name=issue_ref.provider_name,
            provider_source=issue_ref.provider_source,
            native_issue_id=issue_ref.native_issue_id,
            display_ref=issue_ref.display_ref,
        ),
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=labels,
        source_order=source_order,
        issue_text=issue_text,
        acceptance_summary=section.acceptance_summary,
        source_url=source_url,
    )


def remote_issue_selection(
    issue: object,
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
    provider: object | None = None,
    source_order: int = 1,
) -> IssueSelection:
    provider_class, issue_class = provider_runtime(provider_key)
    resolved_provider = provider if provider is not None else provider_class(config)
    if not isinstance(issue, issue_class):
        raise TypeError(f"expected {issue_class.__name__}")
    if not isinstance(resolved_provider, provider_class):
        raise TypeError(f"expected {provider_class.__name__}")
    issue_file = resolved_provider.issue_file(issue)
    text = resolved_provider.materialized_issue_text(issue)
    section = parse_issue_text(text)
    issue_ref = issue.issue_ref
    source_label = f"{label_prefix} {issue.display_ref}"
    work_context = IssueWorkContext(
        provider_type=provider_key,
        source_display_ref=issue.display_ref,
        editable_workfile=issue_file,
        source_issue_file=None,
        workfile_path=issue_file,
        provider_ref=issue_ref.stable_key,
        source_display_label=source_label,
        selected_issue_text=text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=text,
        mode="remote",
    )
    return IssueSelection(
        issue_file=issue_file,
        text=text,
        task=remote_issue_task(
            issue_ref=issue_ref,
            section=section,
            labels=issue.labels,
            source_order=source_order,
            issue_text=text,
            source_url=issue.url,
        ),
        work_context=work_context,
        issue_ref=issue_ref,
        source_url=issue.url,
        lifecycle=remote_issue_lifecycle(
            config,
            provider_key=provider_key,
            issue_ref=issue_ref,
        ),
        provider_name=issue_ref.provider_name,
        provider_issue_id=issue_ref.stable_key,
        provider_issue_ref=issue_ref.display_ref,
        source_label=source_label,
        workfile_path=issue_file,
    )


def iter_remote_issue_selections(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
) -> tuple[IssueSelection, ...]:
    provider_class, _issue_class = provider_runtime(provider_key)
    provider = provider_class(config)
    return tuple(
        remote_issue_selection(
            issue,
            config,
            provider_key=provider_key,
            label_prefix=label_prefix,
            provider=provider,
            source_order=source_order,
        )
        for source_order, issue in enumerate(provider.list_open_issues(), start=1)
    )


def planned_remote_issue_entries(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
    limit: int | None,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> tuple[PlannedIssueEntry, ...]:
    if limit is not None and limit <= 0:
        return ()
    planned: list[PlannedIssueEntry] = []
    for source_order, selection in enumerate(
        iter_remote_issue_selections(
            config,
            provider_key=provider_key,
            label_prefix=label_prefix,
        ),
        start=1,
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        if lock_manager is not None:
            assert selection.issue_ref is not None
            conflict = inspect_issue_conflict(
                lock_manager,
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
            )
            if conflict is not None:
                continue
        planned.append(
            PlannedIssueEntry(
                issue_file=selection.issue_file,
                heading=section.title,
                display_title=section.display_title,
                source_order=source_order,
                status=section.status,
                acceptance_criteria=section.acceptance_summary,
                task=selection.task,
                provider_name=selection.provider_name,
                provider_issue_id=selection.provider_issue_id,
                provider_issue_ref=selection.provider_issue_ref,
                source_label=selection.source_label,
                workfile_path=selection.workfile_path,
            )
        )
        if limit is not None and len(planned) >= limit:
            break
    return tuple(planned)


def next_remote_issue_selection(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
) -> IssueSelection | None:
    selections = iter_remote_issue_selections(
        config,
        provider_key=provider_key,
        label_prefix=label_prefix,
    )
    return selections[0] if selections else None


def next_remote_issue_selection_with_lock(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in iter_remote_issue_selections(
        config,
        provider_key=provider_key,
        label_prefix=label_prefix,
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        try:
            assert selection.issue_ref is not None
            lease = lock_manager.acquire(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
                source_url=selection.source_url,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueSelection(
            issue_file=selection.issue_file,
            text=selection.text,
            task=selection.task,
            work_context=selection.work_context,
            lock=lease,
            issue_ref=selection.issue_ref,
            source_url=selection.source_url,
            lifecycle=selection.lifecycle,
            provider_name=selection.provider_name,
            provider_issue_id=selection.provider_issue_id,
            provider_issue_ref=selection.provider_issue_ref,
            source_label=selection.source_label,
            workfile_path=selection.workfile_path,
        )
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def next_remote_issue_selection_for_planning(
    config: IssueSourceConfig,
    *,
    provider_key: str,
    label_prefix: str,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in iter_remote_issue_selections(
        config,
        provider_key=provider_key,
        label_prefix=label_prefix,
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        assert selection.issue_ref is not None
        conflict = inspect_issue_conflict(
            lock_manager,
            issue_file=selection.issue_file,
            issue_title=section.display_title,
            owner=owner,
            issue_ref=selection.issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return selection
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def planned_remote_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    binding = configured_remote_provider(config)
    if binding is None:
        return ()
    return planned_remote_issue_entries(
        config,
        provider_key=binding.provider_key,
        label_prefix=binding.label_prefix,
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_remote_issue(config: IssueSourceConfig) -> IssueSelection | None:
    binding = configured_remote_provider(config)
    if binding is None:
        return None
    return next_remote_issue_selection(
        config,
        provider_key=binding.provider_key,
        label_prefix=binding.label_prefix,
    )


def find_next_remote_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    binding = configured_remote_provider(config)
    if binding is None:
        return None
    return next_remote_issue_selection_with_lock(
        config,
        provider_key=binding.provider_key,
        label_prefix=binding.label_prefix,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_remote_issue_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    binding = configured_remote_provider(config)
    if binding is None:
        return None
    return next_remote_issue_selection_for_planning(
        config,
        provider_key=binding.provider_key,
        label_prefix=binding.label_prefix,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
