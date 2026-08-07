from __future__ import annotations

import re
from pathlib import Path

from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    is_terminal_issue_status,
)
from jeeves_core.issues.models import IssueSection
from jeeves_core.issues.results import RESULTS_BLOCK_START

ISSUE_HEADING_PATTERN = re.compile(r"^#{1,2}\s+Issue\s+(?P<native_id>[^:]+):")
SYNTHETIC_ACCEPTANCE_TEXT = "Resolve the issue described by the source ticket."
SYNTHETIC_ACCEPTANCE_LINE = f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"


def is_issue_heading(line: str) -> bool:
    return line.startswith(("# Issue ", "## Issue ")) and ":" in line


def issue_heading_native_id(issue_heading: str) -> str:
    match = ISSUE_HEADING_PATTERN.match(issue_heading)
    if match is not None:
        return match.group("native_id").strip()
    return issue_heading.strip()


def issue_heading_title(issue_heading: str) -> str:
    return issue_heading.split(": ", 1)[1] if ": " in issue_heading else issue_heading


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
            acceptance_heading_index + 1,
            SYNTHETIC_ACCEPTANCE_LINE,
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
    has_completion_publication = False

    for line in body_lines:
        if RESULTS_BLOCK_START in line:
            has_completion_publication = True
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
        has_completion_publication=has_completion_publication,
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
    return _build_issue_section(lines[0].rstrip("\n"), lines[1:])


def is_actionable_issue_section(section: IssueSection) -> bool:
    if section.has_completion_publication and not section.has_open_review_acceptance:
        return False
    is_terminal = (
        section.status is not None and is_terminal_issue_status(section.status)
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
