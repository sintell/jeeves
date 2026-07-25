from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from jeeves_core.config import Config

TERMINAL_ISSUE_STATUSES = {
    "closed",
    "superseded",
    "cancelled",
    "rejected",
    "won't do",
    "wont do",
    "done",
}


@dataclass(frozen=True)
class IssueSelection:
    issue_file: Path
    text: str


@dataclass(frozen=True)
class IssueSection:
    title: str
    body: str
    status: str | None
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
        in_acceptance = False
        acceptance_lines: list[str] = []
        has_open_acceptance = False
        has_open_review_acceptance = False

        for line in body_lines:
            if line.startswith("- **Status**:"):
                status = line.split(":", 1)[1].strip()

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


def extract_next_issue(issues_file: Path) -> str | None:
    for section in parse_issue_sections(issues_file):
        is_terminal = (
            section.status is not None
            and is_terminal_issue_status(section.status)
        )
        if (
            section.has_open_acceptance
            and (not is_terminal or section.has_open_review_acceptance)
        ):
            return section.text
    return None


def extract_issue_by_title(issues_file: Path, issue_title: str) -> str | None:
    for section in parse_issue_sections(issues_file):
        if section.title == issue_title:
            return section.text
    return None


def issue_files(config: Config) -> list[Path]:
    if config.issues_file is not None:
        return [config.issues_file]

    if config.issues_dir is None:
        return []

    return sorted(
        path
        for path in config.issues_dir.iterdir()
        if path.is_file() and os.access(path, os.R_OK)
    )


def issue_source_description(config: Config) -> str:
    if config.issues_file is not None:
        return str(config.issues_file)
    if config.issues_dir is not None:
        return str(config.issues_dir)
    return "no issue source"


def find_next_issue(config: Config) -> IssueSelection | None:
    for issues_file in issue_files(config):
        issue_text = extract_next_issue(issues_file)
        if issue_text is not None:
            return IssueSelection(issue_file=issues_file, text=issue_text)
    return None
