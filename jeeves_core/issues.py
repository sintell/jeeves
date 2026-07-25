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


def extract_next_issue(issues_file: Path) -> str | None:
    lines = read_issue_lines(issues_file)

    current: list[str] = []
    in_issue = False
    in_acceptance = False
    has_open_acceptance = False
    has_open_review_acceptance = False
    is_terminal = False

    def finish_section() -> str | None:
        if (
            in_issue
            and has_open_acceptance
            and (not is_terminal or has_open_review_acceptance)
        ):
            return "".join(current)
        return None

    for line in lines:
        if is_issue_heading(line):
            section = finish_section()
            if section:
                return section

            current = [line]
            in_issue = True
            in_acceptance = False
            has_open_acceptance = False
            has_open_review_acceptance = False
            is_terminal = False
            continue

        if not in_issue:
            continue

        current.append(line)

        if line.startswith("- **Acceptance criteria**:"):
            in_acceptance = True
            continue

        if line.startswith("- **Status**:"):
            is_terminal = is_terminal_issue_status(line.split(":", 1)[1])

        if line.startswith("- **") and not line.startswith(
            "- **Acceptance criteria**:"
        ):
            in_acceptance = False

        if in_acceptance and "- [ ]" in line:
            has_open_acceptance = True
            if "[Review note]" in line:
                has_open_review_acceptance = True

    return finish_section()


def extract_issue_by_title(issues_file: Path, issue_title: str) -> str | None:
    lines = read_issue_lines(issues_file)
    current: list[str] = []
    in_issue = False

    for line in lines:
        if is_issue_heading(line):
            if in_issue:
                return "".join(current)
            in_issue = line.rstrip("\n") == issue_title
            current = [line] if in_issue else []
            continue

        if in_issue:
            current.append(line)

    if in_issue:
        return "".join(current)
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
