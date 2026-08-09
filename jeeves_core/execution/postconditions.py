from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from jeeves_core.core.git_refs import git_commit_exists, resolve_git_commit
from jeeves_core.core.reports import ImplementationReport, ReviewReport
from jeeves_core.issues.parsing import extract_issue_by_title


@dataclass(frozen=True)
class PostconditionResult:
    stage: str
    status: Literal["passed", "failed", "observed"]
    category: str
    message: str


def _result(
    *,
    stage: str,
    status: Literal["passed", "failed", "observed"],
    category: str,
    message: str,
) -> PostconditionResult:
    return PostconditionResult(
        stage=stage,
        status=status,
        category=category,
        message=message,
    )


def git_branch_exists(repository_root: Path, branch: str) -> bool:
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        check=False,
        cwd=repository_root,
        text=True,
    )
    return result.returncode == 0


def _normalize_branch_name(branch: str) -> str:
    return branch.strip().strip("`")


def validate_implementation_postconditions(
    report: ImplementationReport,
    *,
    repository_root: Path,
    issue_file: Path,
    issue_heading: str,
    original_issue_text: str,
    current_branch: str,
) -> list[PostconditionResult]:
    results: list[PostconditionResult] = []

    reported_branch = _normalize_branch_name(report.branch)
    normalized_current_branch = _normalize_branch_name(current_branch)

    if normalized_current_branch:
        if reported_branch == normalized_current_branch:
            results.append(
                _result(
                    stage="implementation",
                    status="passed",
                    category="reported_branch_matches_current_branch",
                    message=(
                        "reported branch matches current branch: "
                        f"{reported_branch}"
                    ),
                )
            )
        else:
            results.append(
                _result(
                    stage="implementation",
                    status="failed",
                    category="reported_branch_mismatch",
                    message=(
                        "reported branch does not match current branch: "
                        f"reported {reported_branch!r}, current "
                        f"{normalized_current_branch!r}"
                    ),
                )
            )
    elif git_branch_exists(repository_root, reported_branch):
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="reported_branch_exists",
                message=f"reported branch exists: {reported_branch}",
            )
        )
    else:
        results.append(
            _result(
                stage="implementation",
                status="failed",
                category="reported_branch_missing",
                message=(
                    "reported branch does not exist while HEAD is detached: "
                    f"{reported_branch!r}"
                ),
            )
        )

    if report.changed_files.strip():
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="reported_changed_files_present",
                message="reported changed files or work summary is present",
            )
        )
    else:
        results.append(
            _result(
                stage="implementation",
                status="failed",
                category="reported_changed_files_missing",
                message=(
                    "reported changed files or work summary is missing from "
                    "implementation report"
                ),
            )
        )

    updated_issue_text = extract_issue_by_title(issue_file, issue_heading)
    if updated_issue_text is None:
        whole_file_text = issue_file.read_text(encoding="utf-8")
        first_line = whole_file_text.splitlines()[0:1]
        if first_line and first_line[0] == issue_heading:
            updated_issue_text = whole_file_text
    if updated_issue_text is None:
        results.append(
            _result(
                stage="implementation",
                status="failed",
                category="issue_section_missing",
                message=f"selected issue section disappeared from {issue_file}",
            )
        )
    elif updated_issue_text != original_issue_text:
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="issue_section_updated",
                message="selected issue section changed after implementation",
            )
        )
    else:
        results.append(
            _result(
                stage="implementation",
                status="observed",
                category="issue_section_not_updated",
                message="selected issue section was not updated after implementation",
            )
        )

    return results


def validate_review_postconditions(
    report: ReviewReport,
    *,
    repository_root: Path,
    base_commit: str | None,
) -> list[PostconditionResult]:
    results: list[PostconditionResult] = []

    if base_commit is None or not base_commit.strip():
        results.append(
            _result(
                stage="review",
                status="failed",
                category="base_commit_missing",
                message="manifest is missing task base commit for review validation",
            )
        )
        return results

    if git_commit_exists(repository_root, report.base_commit.strip()):
        results.append(
            _result(
                stage="review",
                status="passed",
                category="reviewed_base_commit_exists",
                message=f"reviewed base commit exists: {report.base_commit.strip()}",
            )
        )
    else:
        results.append(
            _result(
                stage="review",
                status="failed",
                category="reviewed_base_commit_missing",
                message=(
                    "reviewed base commit does not exist: "
                    f"{report.base_commit.strip()!r}"
                ),
            )
        )

    resolved_review_base_commit = resolve_git_commit(
        repository_root, report.base_commit
    )
    resolved_base_commit = resolve_git_commit(repository_root, base_commit)
    if (
        resolved_review_base_commit is not None
        and resolved_base_commit is not None
        and resolved_review_base_commit == resolved_base_commit
    ):
        results.append(
            _result(
                stage="review",
                status="passed",
                category="reviewed_base_commit_matches_task_base_commit",
                message=(
                    "reviewed base commit matches task base commit: "
                    f"{report.base_commit.strip()}"
                ),
            )
        )
    else:
        results.append(
            _result(
                stage="review",
                status="failed",
                category="reviewed_base_commit_mismatch",
                message=(
                    "reviewed base commit does not match task base commit: "
                    f"reviewed {report.base_commit.strip()!r}, "
                    f"task base {base_commit.strip()!r}"
                ),
            )
        )

    return results
