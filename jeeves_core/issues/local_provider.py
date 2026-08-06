from __future__ import annotations

from pathlib import Path

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.conflicts import inspect_issue_conflict
from jeeves_core.issues.identity import local_issue_provider_ref
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockManager,
    IssueLockOwner,
)
from jeeves_core.issues.markdown import (
    ensure_local_issue_file_acceptance,
    is_actionable_issue_section,
    issue_heading_native_id,
    issue_priority_matches,
    parse_issue_sections,
    parse_issue_text,
)
from jeeves_core.issues.models import (
    NEXT_ISSUE_PRIORITY,
    IssueLifecycle,
    IssueLockSearchResult,
    IssueRef,
    IssueSection,
    IssueSectionFilter,
    IssueSelection,
    IssueTask,
    LocalIssueSectionEntry,
    LocalMarkdownIssueRef,
    PlannedIssueEntry,
)


def local_issue_ref(issue_file: Path, issue_heading: str) -> IssueRef:
    native_issue_id = issue_heading_native_id(issue_heading)
    return IssueRef.for_local_markdown(
        issue_file,
        native_issue_id=native_issue_id,
        display_ref=f"Issue {native_issue_id}",
    )


def local_issue_work_context(
    issue_file: Path, section: IssueSection
) -> IssueWorkContext:
    issue_ref = local_issue_ref(issue_file, section.title)
    provider_ref = local_issue_provider_ref(issue_file, section.title)
    return IssueWorkContext(
        provider_type="local",
        source_display_ref=str(issue_file),
        editable_workfile=issue_file,
        source_issue_file=issue_file,
        workfile_path=issue_file,
        provider_ref=provider_ref.stable_key,
        source_display_label=str(issue_file),
        selected_issue_text=section.text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=section.text,
        mode="local",
    )


def local_issue_task(
    issue_file: Path, section: IssueSection, *, source_order: int
) -> IssueTask:
    return IssueTask(
        issue_ref=local_issue_ref(issue_file, section.title),
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=(),
        source_order=source_order,
        issue_text=section.text,
        acceptance_summary=section.acceptance_summary,
    )


def build_local_issue_work_context(
    issue_file: Path, issue_text: str
) -> IssueWorkContext:
    return local_issue_work_context(issue_file, parse_issue_text(issue_text))


def issue_files(config: IssueSourceConfig) -> list[Path]:
    return list(local_markdown_issue_provider(config).issue_files())


def issue_source_description(config: IssueSourceConfig) -> str:
    if (
        config.github is not None
        or config.forgejo is not None
        or config.jira is not None
    ):
        return config.description()
    return local_markdown_issue_provider(config).description()


class LocalMarkdownIssueProvider:
    def __init__(self, config: IssueSourceConfig) -> None:
        self._config = config

    def issue_files(self) -> tuple[Path, ...]:
        return tuple(self._config.issue_files())

    def description(self) -> str:
        return self._config.description()

    def planned_issue_snapshot(
        self,
        *,
        limit: int | None = None,
        lock_manager: IssueLockManager | None = None,
        owner: IssueLockOwner | None = None,
        include_issue: IssueSectionFilter | None = None,
    ) -> tuple[PlannedIssueEntry, ...]:
        if limit is not None and limit <= 0:
            return ()
        entries = self._iter_issue_section_entries()
        priority_entries = list(
            _planned_issue_entries(
                entries,
                priority=NEXT_ISSUE_PRIORITY,
                lock_manager=lock_manager,
                owner=owner,
                include_issue=include_issue,
            )
        )
        if limit is not None and len(priority_entries) >= limit:
            return tuple(priority_entries[:limit])

        general_entries = list(
            _planned_issue_entries(
                entries,
                priority=None,
                skip_priority=True,
                lock_manager=lock_manager,
                owner=owner,
                include_issue=include_issue,
            )
        )
        planned = priority_entries + general_entries
        if limit is None:
            return tuple(planned)
        return tuple(planned[:limit])

    def find_next_issue(self) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_selection = _issue_selection(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            config=self._config,
        )
        if priority_selection is not None:
            return priority_selection
        return _issue_selection(
            entries,
            priority=None,
            skip_priority=True,
            config=self._config,
        )

    def find_next_issue_with_lock(
        self,
        *,
        lock_manager: IssueLockManager,
        owner: IssueLockOwner,
        include_issue: IssueSectionFilter | None = None,
    ) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_result = _locked_issue_conflicts(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
        if priority_result.selection is not None:
            return priority_result.selection

        general_result = _locked_issue_conflicts(
            entries,
            priority=None,
            lock_manager=lock_manager,
            owner=owner,
            skip_priority=True,
            include_issue=include_issue,
        )
        if general_result.selection is not None:
            return general_result.selection

        conflicts = priority_result.conflicts + general_result.conflicts
        if conflicts:
            raise ActionableIssueLocksError(conflicts)
        return None

    def find_next_issue_for_planning(
        self,
        *,
        lock_manager: IssueLockManager,
        owner: IssueLockOwner | None = None,
        include_issue: IssueSectionFilter | None = None,
    ) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_result = _planned_issue_conflicts(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
        if priority_result.selection is not None:
            return priority_result.selection

        general_result = _planned_issue_conflicts(
            entries,
            priority=None,
            lock_manager=lock_manager,
            owner=owner,
            skip_priority=True,
            include_issue=include_issue,
        )
        if general_result.selection is not None:
            return general_result.selection

        conflicts = priority_result.conflicts + general_result.conflicts
        if conflicts:
            raise ActionableIssueLocksError(conflicts)
        return None

    def _iter_issue_section_entries(self) -> tuple[LocalIssueSectionEntry, ...]:
        entries: list[LocalIssueSectionEntry] = []
        source_order = 1
        for issues_file in self.issue_files():
            ensure_local_issue_file_acceptance(issues_file)
            for section in parse_issue_sections(issues_file):
                entries.append(
                    LocalIssueSectionEntry(
                        issue_file=issues_file,
                        source_order=source_order,
                        section=section,
                        ref=LocalMarkdownIssueRef(
                            issue_file=issues_file.resolve(),
                            heading=section.title,
                            title=section.display_title,
                        ),
                    )
                )
                source_order += 1
        return tuple(entries)


def local_markdown_issue_provider(
    config: IssueSourceConfig,
) -> LocalMarkdownIssueProvider:
    return LocalMarkdownIssueProvider(config)


def _planned_issue_entries(
    entries: tuple[LocalIssueSectionEntry, ...],
    *,
    priority: str | None,
    skip_priority: bool = False,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    planned: list[PlannedIssueEntry] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        if not _issue_entry_available_for_snapshot(
            entry,
            lock_manager=lock_manager,
            owner=owner,
        ):
            continue
        task = local_issue_task(
            entry.issue_file,
            entry.section,
            source_order=entry.source_order,
        )
        planned.append(
            PlannedIssueEntry(
                issue_file=entry.issue_file,
                heading=entry.section.title,
                display_title=entry.section.display_title,
                source_order=entry.source_order,
                status=entry.section.status,
                acceptance_criteria=entry.section.acceptance_summary,
                task=task,
                ref=entry.ref,
            )
        )
    return tuple(planned)


def _issue_selection(
    entries: tuple[LocalIssueSectionEntry, ...],
    *,
    priority: str | None,
    skip_priority: bool = False,
    config: IssueSourceConfig,
) -> IssueSelection | None:
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        return IssueSelection(
            issue_file=entry.issue_file,
            text=entry.section.text,
            task=local_issue_task(
                entry.issue_file,
                entry.section,
                source_order=entry.source_order,
            ),
            work_context=local_issue_work_context(entry.issue_file, entry.section),
            ref=entry.ref,
            issue_ref=local_issue_provider_ref(entry.issue_file, entry.section.title),
            lifecycle=_local_issue_lifecycle(
                config,
                entry.issue_file,
                entry.section.title,
            ),
        )
    return None


def _local_issue_lifecycle(
    config: IssueSourceConfig, issue_file: Path, issue_heading: str
) -> IssueLifecycle:
    if not config.publish_result_enabled:
        return IssueLifecycle()
    from jeeves_core.issues.markdown import publish_local_issue_result

    return IssueLifecycle(
        publish_result=lambda publication: publish_local_issue_result(
            issue_file,
            issue_heading=issue_heading,
            publication=publication,
        )
    )


def _issue_entry_available_for_snapshot(
    entry: LocalIssueSectionEntry,
    *,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
) -> bool:
    if lock_manager is None:
        return True
    issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
    return (
        inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        is None
    )


def _locked_issue_conflicts(
    entries: tuple[LocalIssueSectionEntry, ...],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
        conflict = inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        try:
            lease = lock_manager.acquire(
                issue_file=entry.issue_file,
                issue_title=entry.ref.title,
                owner=owner,
                issue_ref=issue_ref,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueLockSearchResult(
            selection=IssueSelection(
                issue_file=entry.issue_file,
                text=entry.section.text,
                task=local_issue_task(
                    entry.issue_file,
                    entry.section,
                    source_order=entry.source_order,
                ),
                work_context=local_issue_work_context(entry.issue_file, entry.section),
                lock=lease,
                ref=entry.ref,
                issue_ref=issue_ref,
            ),
            conflicts=tuple(conflicts),
        )
    return IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))


def _planned_issue_conflicts(
    entries: tuple[LocalIssueSectionEntry, ...],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
        conflict = inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return IssueLockSearchResult(
            selection=IssueSelection(
                issue_file=entry.issue_file,
                text=entry.section.text,
                task=local_issue_task(
                    entry.issue_file,
                    entry.section,
                    source_order=entry.source_order,
                ),
                work_context=local_issue_work_context(entry.issue_file, entry.section),
                ref=entry.ref,
                issue_ref=issue_ref,
            ),
            conflicts=tuple(conflicts),
        )
    return IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))
