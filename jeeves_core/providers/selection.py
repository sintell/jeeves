from __future__ import annotations

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.issues.local_provider import local_markdown_issue_provider
from jeeves_core.issues.locks import IssueLockManager, IssueLockOwner
from jeeves_core.issues.models import (
    IssueSectionFilter,
    IssueSelection,
    PlannedIssueEntry,
)
from jeeves_core.providers.remote import (
    find_next_remote_issue,
    find_next_remote_issue_for_planning,
    find_next_remote_issue_with_lock,
    planned_remote_issue_snapshot,
)


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    remote_snapshot = planned_remote_issue_snapshot(
        config,
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
    if remote_snapshot:
        return remote_snapshot
    return local_markdown_issue_provider(config).planned_issue_snapshot(
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
    remote_issue = find_next_remote_issue(config)
    if remote_issue is not None:
        return remote_issue
    return local_markdown_issue_provider(config).find_next_issue()


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    remote_issue = find_next_remote_issue_with_lock(
        config,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
    if remote_issue is not None:
        return remote_issue
    return local_markdown_issue_provider(config).find_next_issue_with_lock(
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
    remote_issue = find_next_remote_issue_for_planning(
        config,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
    if remote_issue is not None:
        return remote_issue
    return local_markdown_issue_provider(config).find_next_issue_for_planning(
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
