"""Compatibility exports for issue-domain modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jeeves_core.issues.acceptance import *  # noqa: F403
from jeeves_core.issues.local_provider import *  # noqa: F403
from jeeves_core.issues.markdown import *  # noqa: F403
from jeeves_core.issues.models import *  # noqa: F403
from jeeves_core.issues.selection import *  # noqa: F403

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
