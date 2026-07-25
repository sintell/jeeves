from __future__ import annotations

from dataclasses import dataclass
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


@dataclass(frozen=True)
class IssueSelection:
    issue_file: Path
    text: str
    lock: IssueLockLease | None = None


@dataclass(frozen=True)
class IssueSection:
    title: str
    body: str
    status: str | None
    priority: str | None
    acceptance_lines: tuple[str, ...]
    has_open_acceptance: bool
    has_open_review_acceptance: bool

    @property
    def text(self) -> str:
        return self.title + "\n" + self.body


def is_issue_heading(line: str) -> bool:
    return line.startswith(("# Issue ", "## Issue ")) and ":" in line


def read_issue_lines(issues_file: Path) -> list[str]:
    return issues_file.read_text(encoding="utf-8").splitlines(keepends=True)


def is_terminal_issue_status(status: str) -> bool:
    normalized = status.strip().lower()
    return any(
        normalized == terminal_status or normalized.startswith(f"{terminal_status} ")
        for terminal_status in TERMINAL_ISSUE_STATUSES
    )


def parse_issue_sections(issues_file: Path) -> list[IssueSection]:
    lines = read_issue_lines(issues_file)
    sections: list[IssueSection] = []

    current_title: str | None = None
    current_lines: list[str] = []

    def build_section(title: str, body_lines: list[str]) -> IssueSection:
        status: str | None = None
        priority: str | None = None
        in_acceptance = False
        acceptance_lines: list[str] = []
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
            if "- [ ]" not in line:
                continue

            has_open_acceptance = True
            if "[Review note]" in line:
                has_open_review_acceptance = True

        return IssueSection(
            title=title,
            body="".join(body_lines),
            status=status,
            priority=priority,
            acceptance_lines=tuple(acceptance_lines),
            has_open_acceptance=has_open_acceptance,
            has_open_review_acceptance=has_open_review_acceptance,
        )

    for line in lines:
        if is_issue_heading(line):
            if current_title is not None:
                sections.append(build_section(current_title, current_lines))
            current_title = line.rstrip("\n")
            current_lines = []
            continue

        if current_title is not None:
            current_lines.append(line)

    if current_title is not None:
        sections.append(build_section(current_title, current_lines))

    return sections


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


def issue_files(config: IssueSourceConfig) -> list[Path]:
    return config.issue_files()


def issue_source_description(config: IssueSourceConfig) -> str:
    return config.description()


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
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
) -> IssueSelection | None:
    files = issue_files(config)
    priority_result = _locked_issue_conflicts(
        files,
        priority=NEXT_ISSUE_PRIORITY,
        lock_manager=lock_manager,
        owner=owner,
    )
    if priority_result.selection is not None:
        return priority_result.selection

    general_result = _locked_issue_conflicts(
        files,
        priority=None,
        lock_manager=lock_manager,
        owner=owner,
        skip_priority=True,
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


def _locked_issue_conflicts(
    files: list[Path],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    skip_priority: bool = False,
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
