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


def validate_implementation_postconditions(
    report: ImplementationReport,
    *,
    repository_root: Path,
    issue_file: Path,
    issue_heading: str,
    original_issue_text: str,
    current_branch: str,
    head_commit: str,
) -> list[PostconditionResult]:
    results: list[PostconditionResult] = []

    if current_branch.strip():
        if report.branch.strip() == current_branch.strip():
            results.append(
                _result(
                    stage="implementation",
                    status="passed",
                    category="reported_branch_matches_current_branch",
                    message=(
                        "reported branch matches current branch: "
                        f"{report.branch.strip()}"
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
                        f"reported {report.branch.strip()!r}, current "
                        f"{current_branch.strip()!r}"
                    ),
                )
            )
    elif git_branch_exists(repository_root, report.branch.strip()):
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="reported_branch_exists",
                message=f"reported branch exists: {report.branch.strip()}",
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
                    f"{report.branch.strip()!r}"
                ),
            )
        )

    if git_commit_exists(repository_root, report.commit.strip()):
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="reported_commit_exists",
                message=(
                    f"reported commit exists in repository: {report.commit.strip()}"
                ),
            )
        )
    else:
        results.append(
            _result(
                stage="implementation",
                status="failed",
                category="reported_commit_missing",
                message=(
                    "reported implementation commit does not exist: "
                    f"{report.commit.strip()!r}"
                ),
            )
        )

    resolved_report_commit = resolve_git_commit(repository_root, report.commit)
    resolved_head_commit = resolve_git_commit(repository_root, head_commit)
    if (
        resolved_report_commit is not None
        and resolved_head_commit is not None
        and resolved_report_commit == resolved_head_commit
    ):
        results.append(
            _result(
                stage="implementation",
                status="passed",
                category="head_matches_reported_commit",
                message=(
                    "HEAD matches reported implementation commit: "
                    f"{report.commit.strip()}"
                ),
            )
        )
    else:
        results.append(
            _result(
                stage="implementation",
                status="failed",
                category="head_reported_commit_mismatch",
                message=(
                    "HEAD does not match reported implementation commit: "
                    f"reported {report.commit.strip()!r}, HEAD {head_commit.strip()!r}"
                ),
            )
        )

    updated_issue_text = extract_issue_by_title(issue_file, issue_heading)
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
    implementation_commit: str | None,
) -> list[PostconditionResult]:
    results: list[PostconditionResult] = []

    if implementation_commit is None or not implementation_commit.strip():
        results.append(
            _result(
                stage="review",
                status="failed",
                category="implementation_commit_missing",
                message=(
                    "manifest is missing implementation commit for review validation"
                ),
            )
        )
        return results

    if git_commit_exists(repository_root, report.reviewed_commit.strip()):
        results.append(
            _result(
                stage="review",
                status="passed",
                category="reviewed_commit_exists",
                message=(
                    "reviewed commit exists in repository: "
                    f"{report.reviewed_commit.strip()}"
                ),
            )
        )
    else:
        results.append(
            _result(
                stage="review",
                status="failed",
                category="reviewed_commit_missing",
                message=(
                    "reviewed commit does not exist: "
                    f"{report.reviewed_commit.strip()!r}"
                ),
            )
        )

    resolved_review_commit = resolve_git_commit(repository_root, report.reviewed_commit)
    resolved_implementation_commit = resolve_git_commit(
        repository_root, implementation_commit
    )
    if (
        resolved_review_commit is not None
        and resolved_implementation_commit is not None
        and resolved_review_commit == resolved_implementation_commit
    ):
        results.append(
            _result(
                stage="review",
                status="passed",
                category="reviewed_commit_matches_implementation_commit",
                message=(
                    "reviewed commit matches recorded implementation commit: "
                    f"{report.reviewed_commit.strip()}"
                ),
            )
        )
    else:
        results.append(
            _result(
                stage="review",
                status="failed",
                category="reviewed_commit_mismatch",
                message=(
                    "reviewed commit does not match recorded implementation commit: "
                    f"reviewed {report.reviewed_commit.strip()!r}, "
                    f"implementation {implementation_commit.strip()!r}"
                ),
            )
        )

    return results
