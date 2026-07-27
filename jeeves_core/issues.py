from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from jeeves_core.config import IssueSourceConfig
from jeeves_core.issue_identity import IssueIdentity
from jeeves_core.issue_locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockLease,
    IssueLockManager,
    IssueLockOwner,
)

TERMINAL_ISSUE_STATUSES = {
    "closed",
    "superseded",
    "cancelled",
    "rejected",
    "won't do",
    "wont do",
    "done",
}

NEXT_ISSUE_PRIORITY = "next"
IssueSectionFilter = Callable[[Path, "IssueSection"], bool]


@dataclass(frozen=True)
class IssueSelection:
    issue_file: Path
    text: str
    lock: IssueLockLease | None = None
    identity: IssueIdentity | None = None


@dataclass(frozen=True)
class AcceptanceCriterionItem:
    text: str
    checked: bool


@dataclass(frozen=True)
class AcceptanceCriteriaSummary:
    total_count: int
    completed_count: int
    open_count: int
    open_review_note_count: int
    items: tuple[AcceptanceCriterionItem, ...] = ()


@dataclass(frozen=True)
class PlannedIssueEntry:
    issue_file: Path
    heading: str
    display_title: str
    source_order: int
    status: str | None
    acceptance_criteria: AcceptanceCriteriaSummary


@dataclass(frozen=True)
class IssueSection:
    title: str
    body: str
    status: str | None
    priority: str | None
    acceptance_lines: tuple[str, ...]
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...]
    acceptance_total_count: int
    acceptance_completed_count: int
    acceptance_open_count: int
    acceptance_open_review_count: int
    has_open_acceptance: bool
    has_open_review_acceptance: bool

    @property
    def text(self) -> str:
        return self.title + "\n" + self.body

    @property
    def display_title(self) -> str:
        return self.title.split(": ", 1)[1] if ": " in self.title else self.title

    @property
    def acceptance_summary(self) -> AcceptanceCriteriaSummary:
        return AcceptanceCriteriaSummary(
            total_count=self.acceptance_total_count,
            completed_count=self.acceptance_completed_count,
            open_count=self.acceptance_open_count,
            open_review_note_count=self.acceptance_open_review_count,
            items=self.acceptance_criteria_items,
        )


def is_issue_heading(line: str) -> bool:
    return line.startswith(("# Issue ", "## Issue ")) and ":" in line


def read_issue_lines(issues_file: Path) -> list[str]:
    return issues_file.read_text(encoding="utf-8").splitlines(keepends=True)


def _acceptance_criterion_item(line: str) -> AcceptanceCriterionItem | None:
    stripped = line.lstrip()
    checked = False
    if stripped.startswith("- [x]") or stripped.startswith("- [X]"):
        checked = True
    elif not stripped.startswith("- [ ]"):
        return None
    return AcceptanceCriterionItem(text=stripped[5:].strip(), checked=checked)


def _build_issue_section(title: str, body_lines: list[str]) -> IssueSection:
    status: str | None = None
    priority: str | None = None
    in_acceptance = False
    acceptance_lines: list[str] = []
    acceptance_criteria_items: list[AcceptanceCriterionItem] = []
    acceptance_total_count = 0
    acceptance_completed_count = 0
    acceptance_open_count = 0
    acceptance_open_review_count = 0
    has_open_acceptance = False
    has_open_review_acceptance = False

    for line in body_lines:
        if line.startswith("- **Status**:"):
            status = line.split(":", 1)[1].strip()
        if line.startswith("- **Priority**:"):
            priority = line.split(":", 1)[1].strip()

        if line.startswith("- **Acceptance criteria**:"):
            in_acceptance = True
            continue

        if line.startswith("- **") and not line.startswith(
            "- **Acceptance criteria**:"
        ):
            in_acceptance = False

        if not in_acceptance:
            continue

        acceptance_lines.append(line)
        criterion = _acceptance_criterion_item(line)
        if criterion is None:
            continue
        acceptance_criteria_items.append(criterion)
        acceptance_total_count += 1
        if criterion.checked:
            acceptance_completed_count += 1
            continue

        acceptance_open_count += 1
        has_open_acceptance = True
        if "[Review note]" in line:
            acceptance_open_review_count += 1
            has_open_review_acceptance = True

    return IssueSection(
        title=title,
        body="".join(body_lines),
        status=status,
        priority=priority,
        acceptance_lines=tuple(acceptance_lines),
        acceptance_criteria_items=tuple(acceptance_criteria_items),
        acceptance_total_count=acceptance_total_count,
        acceptance_completed_count=acceptance_completed_count,
        acceptance_open_count=acceptance_open_count,
        acceptance_open_review_count=acceptance_open_review_count,
        has_open_acceptance=has_open_acceptance,
        has_open_review_acceptance=has_open_review_acceptance,
    )


def is_terminal_issue_status(status: str) -> bool:
    normalized = status.strip().lower()
    return any(
        normalized == terminal_status or normalized.startswith(f"{terminal_status} ")
        for terminal_status in TERMINAL_ISSUE_STATUSES
    )


def parse_issue_sections_text(issue_text: str) -> list[IssueSection]:
    lines = issue_text.splitlines(keepends=True)
    sections: list[IssueSection] = []

    current_title: str | None = None
    current_lines: list[str] = []

    for line in lines:
        if is_issue_heading(line):
            if current_title is not None:
                sections.append(_build_issue_section(current_title, current_lines))
            current_title = line.rstrip("\n")
            current_lines = []
            continue

        if current_title is not None:
            current_lines.append(line)

    if current_title is not None:
        sections.append(_build_issue_section(current_title, current_lines))

    return sections


def parse_issue_sections(issues_file: Path) -> list[IssueSection]:
    return parse_issue_sections_text(issues_file.read_text(encoding="utf-8"))


def parse_issue_text(issue_text: str) -> IssueSection:
    lines = issue_text.splitlines(keepends=True)
    if not lines:
        raise ValueError("issue text must not be empty")
    title = lines[0].rstrip("\n")
    return _build_issue_section(title, lines[1:])


def is_actionable_issue_section(section: IssueSection) -> bool:
    is_terminal = section.status is not None and is_terminal_issue_status(
        section.status
    )
    return section.has_open_acceptance and (
        not is_terminal or section.has_open_review_acceptance
    )


def issue_priority_matches(section: IssueSection, priority: str) -> bool:
    return section.priority is not None and section.priority.strip().lower() == priority


def extract_next_issue(issues_file: Path, *, priority: str | None = None) -> str | None:
    for section in parse_issue_sections(issues_file):
        if priority is not None and not issue_priority_matches(section, priority):
            continue
        if is_actionable_issue_section(section):
            return section.text
    return None


def extract_issue_by_title(issues_file: Path, issue_title: str) -> str | None:
    for section in parse_issue_sections(issues_file):
        if section.title == issue_title:
            return section.text
    return None


def find_issue_section_by_display_title(
    issues_file: Path, issue_title: str
) -> IssueSection | None:
    for section in parse_issue_sections(issues_file):
        if section.display_title == issue_title:
            return section
    return None


def find_unique_issue_section_by_display_title(
    issues_file: Path, issue_title: str
) -> IssueSection | None:
    matched_section: IssueSection | None = None
    for section in parse_issue_sections(issues_file):
        if section.display_title != issue_title:
            continue
        if matched_section is not None:
            return None
        matched_section = section
    return matched_section


def find_issue_section_by_heading(
    issues_file: Path, issue_heading: str
) -> IssueSection | None:
    for section in parse_issue_sections(issues_file):
        if section.title == issue_heading:
            return section
    return None


def find_issue_section_by_heading_in_text(
    issue_text: str, issue_heading: str
) -> IssueSection | None:
    for section in parse_issue_sections_text(issue_text):
        if section.title == issue_heading:
            return section
    return None


def issue_files(config: IssueSourceConfig) -> list[Path]:
    return config.issue_files()


def issue_source_description(config: IssueSourceConfig) -> str:
    return config.description()


def claim_issue_for_execution(config: IssueSourceConfig, issue: IssueSelection) -> None:
    if not config.is_github or issue.identity is None:
        return
    from jeeves_core.github_issues import GitHubIssueProvider

    GitHubIssueProvider(config).claim(issue.identity)


def complete_issue_after_review(
    config: IssueSourceConfig, issue: IssueSelection
) -> None:
    if not config.is_github or issue.identity is None:
        return
    from jeeves_core.github_issues import GitHubIssueProvider

    GitHubIssueProvider(config).complete(issue.identity)


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    if config.is_github:
        return _planned_github_issue_entries(
            config,
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if limit is not None and limit <= 0:
        return ()
    files = issue_files(config)
    priority_entries = list(
        _planned_issue_entries(
            files,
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
            files,
            priority=None,
            skip_priority=True,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    )
    entries = priority_entries + general_entries
    if limit is None:
        return tuple(entries)
    return tuple(entries[:limit])


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
    if config.is_github:
        return _next_github_issue_selection(config)
    files = issue_files(config)
    for issues_file in files:
        issue_text = extract_next_issue(issues_file, priority=NEXT_ISSUE_PRIORITY)
        if issue_text is not None:
            return IssueSelection(issue_file=issues_file, text=issue_text)
    for issues_file in files:
        issue_text = extract_next_issue(issues_file)
        if issue_text is not None:
            return IssueSelection(issue_file=issues_file, text=issue_text)
    return None


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    if config.is_github:
        return _next_github_issue_selection_with_lock(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    files = issue_files(config)
    priority_result = _locked_issue_conflicts(
        files,
        priority=NEXT_ISSUE_PRIORITY,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
    if priority_result.selection is not None:
        return priority_result.selection

    general_result = _locked_issue_conflicts(
        files,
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
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    if config.is_github:
        return _next_github_issue_selection_for_planning(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    files = issue_files(config)
    priority_result = _planned_issue_conflicts(
        files,
        priority=NEXT_ISSUE_PRIORITY,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )
    if priority_result.selection is not None:
        return priority_result.selection

    general_result = _planned_issue_conflicts(
        files,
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


@dataclass(frozen=True)
class _IssueLockSearchResult:
    selection: IssueSelection | None
    conflicts: tuple[IssueLockConflict, ...]


@dataclass(frozen=True)
class _IssueSectionEntry:
    issue_file: Path
    source_order: int
    section: IssueSection


def _iter_issue_section_entries(files: list[Path]) -> tuple[_IssueSectionEntry, ...]:
    entries: list[_IssueSectionEntry] = []
    source_order = 1
    for issues_file in files:
        for section in parse_issue_sections(issues_file):
            entries.append(
                _IssueSectionEntry(
                    issue_file=issues_file,
                    source_order=source_order,
                    section=section,
                )
            )
            source_order += 1
    return tuple(entries)


def _planned_issue_entries(
    files: list[Path],
    *,
    priority: str | None,
    skip_priority: bool = False,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    planned: list[PlannedIssueEntry] = []
    for entry in _iter_issue_section_entries(files):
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
        planned.append(
            PlannedIssueEntry(
                issue_file=entry.issue_file,
                heading=entry.section.title,
                display_title=entry.section.display_title,
                source_order=entry.source_order,
                status=entry.section.status,
                acceptance_criteria=entry.section.acceptance_summary,
            )
        )
    return tuple(planned)


def _github_issue_selection(issue: object, config: IssueSourceConfig) -> IssueSelection:
    from jeeves_core.github_issues import GitHubIssue, GitHubIssueProvider

    provider = GitHubIssueProvider(config)
    github_issue = issue
    if not isinstance(github_issue, GitHubIssue):
        raise TypeError("expected GitHubIssue")
    issue_file = provider.issue_file(github_issue)
    text = provider.materialized_issue_text(github_issue)
    return IssueSelection(
        issue_file=issue_file,
        text=text,
        identity=github_issue.identity,
    )


def _iter_github_issue_selections(
    config: IssueSourceConfig,
) -> tuple[IssueSelection, ...]:
    from jeeves_core.github_issues import GitHubIssueProvider

    provider = GitHubIssueProvider(config)
    return tuple(
        _github_issue_selection(issue, config) for issue in provider.list_open_issues()
    )


def _planned_github_issue_entries(
    config: IssueSourceConfig,
    *,
    limit: int | None,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> tuple[PlannedIssueEntry, ...]:
    if limit is not None and limit <= 0:
        return ()
    planned: list[PlannedIssueEntry] = []
    for source_order, selection in enumerate(
        _iter_github_issue_selections(config), start=1
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        if lock_manager is not None:
            conflict = lock_manager.inspect_conflict(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                identity=selection.identity,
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
            )
        )
        if limit is not None and len(planned) >= limit:
            break
    return tuple(planned)


def _next_github_issue_selection(config: IssueSourceConfig) -> IssueSelection | None:
    selections = _iter_github_issue_selections(config)
    return selections[0] if selections else None


def _next_github_issue_selection_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_github_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        try:
            lease = lock_manager.acquire(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                identity=selection.identity,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueSelection(
            issue_file=selection.issue_file,
            text=selection.text,
            lock=lease,
            identity=selection.identity,
        )
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _next_github_issue_selection_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_github_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        conflict = lock_manager.inspect_conflict(
            issue_file=selection.issue_file,
            issue_title=section.display_title,
            owner=owner,
            identity=selection.identity,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return selection
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _issue_entry_available_for_snapshot(
    entry: _IssueSectionEntry,
    *,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
) -> bool:
    if lock_manager is None:
        return True
    issue_title = entry.section.display_title
    lock_path = lock_manager.lock_path_for_issue(entry.issue_file, issue_title)
    if not lock_path.exists():
        return True
    record = lock_manager.read(lock_path)
    if record is None:
        return False
    if owner is not None and record.run_id == owner.run_id:
        return True
    return False


def _locked_issue_conflicts(
    files: list[Path],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> _IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for issues_file in files:
        for section in parse_issue_sections(issues_file):
            if skip_priority and issue_priority_matches(section, NEXT_ISSUE_PRIORITY):
                continue
            if priority is not None and not issue_priority_matches(section, priority):
                continue
            if not is_actionable_issue_section(section):
                continue
            if include_issue is not None and not include_issue(issues_file, section):
                continue
            issue_heading = section.title
            issue_title = (
                issue_heading.split(": ", 1)[1]
                if ": " in issue_heading
                else issue_heading
            )
            try:
                lease = lock_manager.acquire(
                    issue_file=issues_file,
                    issue_title=issue_title,
                    owner=owner,
                )
            except IssueLockConflict as error:
                conflicts.append(error)
                continue
            return _IssueLockSearchResult(
                selection=IssueSelection(
                    issue_file=issues_file,
                    text=section.text,
                    lock=lease,
                ),
                conflicts=tuple(conflicts),
            )
    return _IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))


def _planned_issue_conflicts(
    files: list[Path],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> _IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for issues_file in files:
        for section in parse_issue_sections(issues_file):
            if skip_priority and issue_priority_matches(section, NEXT_ISSUE_PRIORITY):
                continue
            if priority is not None and not issue_priority_matches(section, priority):
                continue
            if not is_actionable_issue_section(section):
                continue
            if include_issue is not None and not include_issue(issues_file, section):
                continue
            issue_heading = section.title
            issue_title = (
                issue_heading.split(": ", 1)[1]
                if ": " in issue_heading
                else issue_heading
            )
            conflict = lock_manager.inspect_conflict(
                issue_file=issues_file,
                issue_title=issue_title,
                owner=owner,
            )
            if conflict is not None:
                conflicts.append(conflict)
                continue
            return _IssueLockSearchResult(
                selection=IssueSelection(issue_file=issues_file, text=section.text),
                conflicts=tuple(conflicts),
            )
    return _IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))
