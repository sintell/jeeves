from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from jeeves_core.core.config import (
    BudgetConfig,
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.reports import ImplementationReport, ReviewReport, UsageTotals
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.loop import run_iteration
from jeeves_core.execution.postconditions import (
    validate_implementation_postconditions,
    validate_review_postconditions,
)
from jeeves_core.persistence.runlog import LogWriter


def make_config(issue_file: Path) -> Config:
    return Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            debug=False,
            keep_temp=False,
            resume_manifest=None,
            budgets=BudgetConfig(),
            quality_gates=(),
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "issue-28-postconditions")
    git(repo, "config", "user.name", "Jeeves Tests")
    git(repo, "config", "user.email", "jeeves@example.com")
    git(repo, "config", "commit.gpgsign", "false")
    return repo


def read_manifest(artifact_dir: Path) -> dict[str, Any]:
    return json.loads((artifact_dir / "run-manifest.json").read_text(encoding="utf-8"))


def test_validate_implementation_postconditions_allows_detached_head_branch_lookup(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "028-issue.md"
    original_issue_text = (
        "# Issue 28: Add git postcondition validation\n- **Status**: Open\n"
    )
    updated_issue_text = (
        "# Issue 28: Add git postcondition validation\n"
        "- **Status**: Open\n"
        "- **Results**: updated\n"
    )
    issue_file.write_text(original_issue_text, encoding="utf-8")
    git(repo, "add", "028-issue.md")
    git(repo, "commit", "-m", "chore: seed issue")
    commit = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "--detach", commit)
    issue_file.write_text(updated_issue_text, encoding="utf-8")

    results = validate_implementation_postconditions(
        ImplementationReport(
            issue_title="Add git postcondition validation",
            branch="issue-28-postconditions",
            commit=commit,
            quality_gates="none",
            assumptions="none",
            follow_up="none",
        ),
        repository_root=repo,
        issue_file=issue_file,
        issue_heading="# Issue 28: Add git postcondition validation",
        original_issue_text=original_issue_text,
        current_branch="",
        head_commit=commit,
    )

    assert [result.status for result in results] == [
        "passed",
        "passed",
        "passed",
        "passed",
    ]
    assert results[0].category == "reported_branch_exists"


def test_validate_review_postconditions_rejects_review_commit_mismatch(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "028-issue.md"
    issue_file.write_text("seed\n", encoding="utf-8")
    git(repo, "add", "028-issue.md")
    git(repo, "commit", "-m", "chore: seed issue")
    results = validate_review_postconditions(
        report=ReviewReport(
            issue_title="Example",
            reviewed_commit="def456",
            findings="none",
            review_notes="none",
        ),
        repository_root=repo,
        implementation_commit="abc123",
    )

    assert [result.status for result in results] == ["failed", "failed"]
    assert [result.category for result in results] == [
        "reviewed_commit_missing",
        "reviewed_commit_mismatch",
    ]


def test_validate_implementation_postconditions_keeps_fatal_failures(
    tmp_path: Path,
) -> None:
    # Unchanged issue sections should stay observable without aborting the run.
    repo = init_repo(tmp_path)
    issue_file = repo / "028-issue.md"
    issue_text = "# Issue 28: Add git postcondition validation\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "028-issue.md")
    git(repo, "commit", "-m", "chore: seed issue")
    head_commit = git(repo, "rev-parse", "HEAD")

    unchanged_results = validate_implementation_postconditions(
        ImplementationReport(
            issue_title="Add git postcondition validation",
            branch=git(repo, "branch", "--show-current"),
            commit=head_commit,
            quality_gates="none",
            assumptions="none",
            follow_up="none",
        ),
        repository_root=repo,
        issue_file=issue_file,
        issue_heading="# Issue 28: Add git postcondition validation",
        original_issue_text=issue_text,
        current_branch=git(repo, "branch", "--show-current"),
        head_commit=head_commit,
    )

    assert [result.status for result in unchanged_results] == [
        "passed",
        "passed",
        "passed",
        "observed",
    ]
    assert unchanged_results[-1].category == "issue_section_not_updated"

    fatal_results = validate_implementation_postconditions(
        ImplementationReport(
            issue_title="Add git postcondition validation",
            branch="wrong-branch",
            commit="deadbeef",
            quality_gates="none",
            assumptions="none",
            follow_up="none",
        ),
        repository_root=repo,
        issue_file=issue_file,
        issue_heading="# Issue 28: Add git postcondition validation",
        original_issue_text=issue_text,
        current_branch=git(repo, "branch", "--show-current"),
        head_commit=head_commit,
    )

    assert [result.category for result in fatal_results[:3]] == [
        "reported_branch_mismatch",
        "reported_commit_missing",
        "head_reported_commit_mismatch",
    ]
    assert all(result.status == "failed" for result in fatal_results[:3])

    missing_section_results = validate_implementation_postconditions(
        ImplementationReport(
            issue_title="Add git postcondition validation",
            branch=git(repo, "branch", "--show-current"),
            commit=head_commit,
            quality_gates="none",
            assumptions="none",
            follow_up="none",
        ),
        repository_root=repo,
        issue_file=issue_file,
        issue_heading="# Issue 28: Missing section",
        original_issue_text=issue_text,
        current_branch=git(repo, "branch", "--show-current"),
        head_commit=head_commit,
    )

    assert missing_section_results[-1].category == "issue_section_missing"
    assert missing_section_results[-1].status == "failed"


def test_run_iteration_records_postcondition_results_in_manifest_and_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    monkeypatch.chdir(repo)
    issue_file = repo / "028-issue.md"
    issue_text = (
        "# Issue 28: Add git postcondition validation\n"
        "\n"
        "- **Status**: Open\n"
        "- **Results**:\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "028-issue.md")
    git(repo, "commit", "-m", "chore: seed issue")
    config = make_config(issue_file)

    class CommittingBackend:
        def __init__(self) -> None:
            self.implementation_commit = ""

        def run(self, request: AgentRequest) -> AgentResult:
            if request.report_prefixes == ("Implemented issue",):
                issue_file.write_text(
                    issue_text
                    + "- **Action plan**: added\n- **Results**: implemented\n",
                    encoding="utf-8",
                )
                git(repo, "add", "028-issue.md")
                git(repo, "commit", "-m", "feat: implement issue 28")
                self.implementation_commit = git(repo, "rev-parse", "HEAD")
                report = "\n".join(
                    [
                        "Implemented issue: Add git postcondition validation",
                        f"Branch: {git(repo, 'branch', '--show-current')}",
                        f"Commit: {self.implementation_commit}",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Add git postcondition validation",
                        f"Commit: {self.implementation_commit}",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            CommittingBackend(),
            1,
            issue_file,
            issue_text,
        )

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] is None
    postconditions = issue_entry["postconditions"]
    assert [entry["status"] for entry in postconditions] == [
        "passed",
        "passed",
        "passed",
        "passed",
        "passed",
        "passed",
    ]
    assert [entry["category"] for entry in postconditions] == [
        "reported_branch_matches_current_branch",
        "reported_commit_exists",
        "head_matches_reported_commit",
        "issue_section_updated",
        "reviewed_commit_exists",
        "reviewed_commit_matches_implementation_commit",
    ]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Postcondition validation: stage=implementation status=passed" in log_text
    assert "Postcondition validation: stage=review status=passed" in log_text


def test_run_iteration_allows_implementation_without_issue_section_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = init_repo(tmp_path)
    monkeypatch.chdir(repo)
    issue_file = repo / "028-issue.md"
    issue_text = "# Issue 28: Add git postcondition validation\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "028-issue.md")
    git(repo, "commit", "-m", "chore: seed issue")
    config = make_config(issue_file)
    head_commit = git(repo, "rev-parse", "HEAD")

    class NonUpdatingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            if request.report_prefixes == ("Implemented issue",):
                report = "\n".join(
                    [
                        "Implemented issue: Add git postcondition validation",
                        f"Branch: {git(repo, 'branch', '--show-current')}",
                        f"Commit: {head_commit}",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Add git postcondition validation",
                        f"Commit: {head_commit}",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            NonUpdatingBackend(),
            1,
            issue_file,
            issue_text,
        )

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    implementation_stage = issue_entry["stages"][0]
    assert issue_entry["failure_category"] is None
    assert (
        implementation_stage["postconditions"][-1]["category"]
        == "issue_section_not_updated"
    )
    assert implementation_stage["postconditions"][-1]["status"] == "observed"
    assert implementation_stage["status"] == "completed"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert (
        "Postcondition validation: stage=implementation status=observed "
        "category=issue_section_not_updated"
    ) in log_text
