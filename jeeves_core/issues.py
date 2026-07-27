from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha1
from pathlib import Path

from jeeves_core.config import IssueSourceConfig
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
SYNTHETIC_ACCEPTANCE_TEXT = "Resolve the issue described by the source ticket."
SYNTHETIC_ACCEPTANCE_LINE = f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"
ISSUE_WORKFILE_DIRECTORY = "issue-workfiles"


@dataclass(frozen=True)
class IssueWorkContext:
    workfile_path: Path
    provider_ref: str
    source_display_label: str
    selected_issue_text: str
    source_issue_file: Path | None = None


@dataclass(frozen=True)
class IssueSelection:
    issue_file: Path
    text: str
    work_context: IssueWorkContext | None = None
    lock: IssueLockLease | None = None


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


def local_issue_provider_ref(issue_file: Path, issue_heading: str) -> str:
    return f"local:{issue_file.resolve()}#{issue_heading}"


def build_local_issue_work_context(
    issue_file: Path, issue_text: str
) -> IssueWorkContext:
    issue_heading = issue_text.splitlines()[0]
    return IssueWorkContext(
        workfile_path=issue_file,
        provider_ref=local_issue_provider_ref(issue_file, issue_heading),
        source_display_label=str(issue_file),
        selected_issue_text=issue_text,
        source_issue_file=issue_file,
    )


def _materialized_workfile_name(provider_ref: str) -> str:
    safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "-", provider_ref).strip("-._")
    safe_ref = safe_ref[:40] or "issue"
    digest = sha1(provider_ref.encode("utf-8")).hexdigest()[:12]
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
    return IssueWorkContext(
        workfile_path=workfile_path,
        provider_ref=provider_ref,
        source_display_label=source_display_label,
        selected_issue_text=selected_issue_text,
    )


def _acceptance_criterion_item(line: str) -> AcceptanceCriterionItem | None:
    stripped = line.lstrip()
    checked = False
    if stripped.startswith("- [x]") or stripped.startswith("- [X]"):
        checked = True
    elif not stripped.startswith("- [ ]"):
        return None
    return AcceptanceCriterionItem(text=stripped[5:].strip(), checked=checked)


def synthesize_issue_text_acceptance(issue_text: str) -> tuple[str, bool]:
    section = parse_issue_text(issue_text)
    if section.acceptance_total_count > 0:
        return issue_text, False

    lines = issue_text.splitlines(keepends=True)
    if not lines:
        raise ValueError("issue text must not be empty")

    title_line = lines[0]
    body_lines = lines[1:]
    acceptance_heading_index: int | None = None
    for index, line in enumerate(body_lines):
        if line.startswith("- **Acceptance criteria**:"):
            acceptance_heading_index = index
            break

    if acceptance_heading_index is not None:
        updated_body_lines = list(body_lines)
        updated_body_lines.insert(
            acceptance_heading_index + 1, SYNTHETIC_ACCEPTANCE_LINE
        )
        return "".join([title_line, *updated_body_lines]), True

    body_text = "".join(body_lines)
    separator = ""
    if body_text and not body_text.endswith("\n"):
        body_text += "\n"
    if body_text and not body_text.endswith("\n\n"):
        separator = "\n"
    return (
        title_line
        + body_text
        + separator
        + "- **Acceptance criteria**:\n"
        + SYNTHETIC_ACCEPTANCE_LINE,
        True,
    )


def synthesize_issue_document_acceptance(document_text: str) -> tuple[str, bool]:
    lines = document_text.splitlines(keepends=True)
    rebuilt: list[str] = []
    current_section_lines: list[str] = []
    changed = False

    for line in lines:
        if is_issue_heading(line):
            if current_section_lines:
                updated_section_text, section_changed = (
                    synthesize_issue_text_acceptance("".join(current_section_lines))
                )
                rebuilt.append(updated_section_text)
                changed = changed or section_changed
            current_section_lines = [line]
            continue
        if current_section_lines:
            current_section_lines.append(line)
            continue
        rebuilt.append(line)

    if current_section_lines:
        updated_section_text, section_changed = synthesize_issue_text_acceptance(
            "".join(current_section_lines)
        )
        rebuilt.append(updated_section_text)
        changed = changed or section_changed

    return "".join(rebuilt), changed


def ensure_local_issue_file_acceptance(issues_file: Path) -> bool:
    original_text = issues_file.read_text(encoding="utf-8")
    updated_text, changed = synthesize_issue_document_acceptance(original_text)
    if changed:
        issues_file.write_text(updated_text, encoding="utf-8")
    return changed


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
    ensure_local_issue_file_acceptance(issues_file)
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


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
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
    files = issue_files(config)
    for issues_file in files:
        issue_text = extract_next_issue(issues_file, priority=NEXT_ISSUE_PRIORITY)
        if issue_text is not None:
            return IssueSelection(
                issue_file=issues_file,
                text=issue_text,
                work_context=build_local_issue_work_context(issues_file, issue_text),
            )
    for issues_file in files:
        issue_text = extract_next_issue(issues_file)
        if issue_text is not None:
            return IssueSelection(
                issue_file=issues_file,
                text=issue_text,
                work_context=build_local_issue_work_context(issues_file, issue_text),
            )
    return None


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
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
        ensure_local_issue_file_acceptance(issues_file)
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
        ensure_local_issue_file_acceptance(issues_file)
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
                    work_context=build_local_issue_work_context(
                        issues_file, section.text
                    ),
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
        ensure_local_issue_file_acceptance(issues_file)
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
                selection=IssueSelection(
                    issue_file=issues_file,
                    text=section.text,
                    work_context=build_local_issue_work_context(
                        issues_file, section.text
                    ),
                ),
                conflicts=tuple(conflicts),
            )
    return _IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))
