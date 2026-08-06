from __future__ import annotations

from pathlib import Path

from jeeves_core.issues.identity import IssueProviderRef
from jeeves_core.issues.locks import IssueLockConflict, IssueLockManager, IssueLockOwner


def inspect_issue_conflict(
    lock_manager: IssueLockManager,
    *,
    issue_file: Path,
    issue_title: str,
    owner: IssueLockOwner | None,
    issue_ref: IssueProviderRef,
) -> IssueLockConflict | None:
    provider_conflict = lock_manager.inspect_conflict(
        issue_file=issue_file,
        issue_title=issue_title,
        owner=owner,
        issue_ref=issue_ref,
    )
    if provider_conflict is not None:
        return provider_conflict
    return lock_manager.inspect_conflict(
        issue_file=issue_file,
        issue_title=issue_title,
        owner=owner,
    )
