from __future__ import annotations

import hashlib
import re
from pathlib import Path

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.local_provider import local_markdown_issue_provider
from jeeves_core.issues.locks import IssueLockManager, IssueLockOwner
from jeeves_core.issues.markdown import synthesize_issue_text_acceptance
from jeeves_core.issues.models import (
    IssueSectionFilter,
    IssueSelection,
    PlannedIssueEntry,
    RemoteLabelPolicy,
)
from jeeves_core.issues.remote_provider import (
    next_remote_issue_selection,
    next_remote_issue_selection_for_planning,
    next_remote_issue_selection_with_lock,
    planned_remote_issue_entries,
)

ISSUE_WORKFILE_DIRECTORY = "issue-workfiles"


def remote_issue_matches_labels(
    labels: tuple[str, ...] | list[str] | set[str],
    *,
    required_labels: tuple[str, ...] = (),
    claim_label: str | None = None,
    done_label: str | None = None,
) -> bool:
    return RemoteLabelPolicy(
        required_labels=required_labels,
        claim_label=claim_label,
        done_label=done_label,
    ).matches(labels)


def _materialized_workfile_name(provider_ref: str) -> str:
    safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "-", provider_ref).strip("-._")
    safe_ref = safe_ref[:40] or "issue"
    digest = hashlib.sha1(provider_ref.encode("utf-8")).hexdigest()[:12]
    return f"{safe_ref}-{digest}.md"


def materialize_remote_issue_work_context(
    *,
    artifact_dir: Path,
    provider_ref: str,
    source_display_label: str,
    issue_text: str,
) -> IssueWorkContext:
    selected_issue_text, _changed = synthesize_issue_text_acceptance(issue_text)
    workfile_path = (
        artifact_dir
        / ISSUE_WORKFILE_DIRECTORY
        / _materialized_workfile_name(provider_ref)
    )
    workfile_path.parent.mkdir(parents=True, exist_ok=True)
    workfile_path.write_text(selected_issue_text, encoding="utf-8")
    provider_type = provider_ref.split(":", 1)[0] if ":" in provider_ref else "remote"
    return IssueWorkContext(
        provider_type=provider_type,
        source_display_ref=source_display_label,
        editable_workfile=workfile_path,
        workfile_path=workfile_path,
        provider_ref=provider_ref,
        source_display_label=source_display_label,
        selected_issue_text=selected_issue_text,
        editable_file=workfile_path,
        execution_issue_text=selected_issue_text,
        mode="remote",
    )


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    if config.github is not None:
        return planned_remote_issue_entries(
            config,
            provider_key="github",
            label_prefix="GitHub",
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return planned_remote_issue_entries(
            config,
            provider_key="forgejo",
            label_prefix="Forgejo",
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return planned_remote_issue_entries(
            config,
            provider_key="jira",
            label_prefix="JIRA",
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    return local_markdown_issue_provider(config).planned_issue_snapshot(
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
    if config.github is not None:
        return next_remote_issue_selection(
            config,
            provider_key="github",
            label_prefix="GitHub",
        )
    if config.forgejo is not None:
        return next_remote_issue_selection(
            config,
            provider_key="forgejo",
            label_prefix="Forgejo",
        )
    if config.jira is not None:
        return next_remote_issue_selection(
            config,
            provider_key="jira",
            label_prefix="JIRA",
        )
    return local_markdown_issue_provider(config).find_next_issue()


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    if config.github is not None:
        return next_remote_issue_selection_with_lock(
            config,
            provider_key="github",
            label_prefix="GitHub",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return next_remote_issue_selection_with_lock(
            config,
            provider_key="forgejo",
            label_prefix="Forgejo",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return next_remote_issue_selection_with_lock(
            config,
            provider_key="jira",
            label_prefix="JIRA",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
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
    if config.github is not None:
        return next_remote_issue_selection_for_planning(
            config,
            provider_key="github",
            label_prefix="GitHub",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return next_remote_issue_selection_for_planning(
            config,
            provider_key="forgejo",
            label_prefix="Forgejo",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return next_remote_issue_selection_for_planning(
            config,
            provider_key="jira",
            label_prefix="JIRA",
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    return local_markdown_issue_provider(config).find_next_issue_for_planning(
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
