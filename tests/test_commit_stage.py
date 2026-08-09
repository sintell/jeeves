from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.errors import JeevesExit
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER
from jeeves_core.core.reports import ImplementationReport, ReviewReport, UsageTotals
from jeeves_core.execution.commit_stage import build_commit_message, run_commit_stage
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.stages import StageDispatchContext, pipeline_stages
from jeeves_core.issues.parsing import parse_issue_text
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        check=check,
        capture_output=True,
        cwd=cwd,
        text=True,
    )
    return result.stdout.strip()


def init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Jeeves Tests")
    git(repo, "config", "user.email", "jeeves@example.com")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "init")
    return repo


def make_config(issue_file: Path) -> Config:
    return Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(iterations=1, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


def prepare_manifest(
    repo: Path, artifact_dir: Path, issue_text: str
) -> tuple[RunManifest, int, Path, str]:
    issue_file = repo / "docs" / "issues" / "130-commit.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    base_commit = git(repo, "rev-parse", "HEAD")
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add automatic commit stage after clean review",
        issue_heading="# Issue 130: Add automatic commit stage after clean review",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=base_commit,
        base_branch="main",
        base_commit=base_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    return manifest, issue_index, issue_file, base_commit


def record_completed_prior_stages(
    manifest: RunManifest, issue_index: int, artifact_dir: Path, base_commit: str
) -> None:
    implementation_prompt = artifact_dir / "implementation.prompt.md"
    implementation_output = artifact_dir / "implementation.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text="implemented",
        parsed_report=ImplementationReport(
            issue_title="Add automatic commit stage after clean review",
            branch="main",
            changed_files="README.md",
            quality_gates="passed",
            assumptions="none",
            follow_up="none",
        ),
        usage=UsageTotals(),
        elapsed_seconds=0.0,
    )
    manifest.record_implementation_changed_files(
        issue_index, changed_files=("README.md",), base_commit=base_commit
    )
    review_prompt = artifact_dir / "review.prompt.md"
    review_output = artifact_dir / "review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text="reviewed",
        parsed_report=ReviewReport(
            issue_title="Add automatic commit stage after clean review",
            base_commit=base_commit,
            findings="none",
            review_notes="none",
        ),
        usage=UsageTotals(),
        elapsed_seconds=0.0,
    )


def start_commit_stage(
    manifest: RunManifest, issue_index: int, artifact_dir: Path
) -> Path:
    attempt_dir = artifact_dir / "iteration-001-commit"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    input_path = attempt_dir / "input.json"
    prompt_path = attempt_dir / "prompt.md"
    output_path = attempt_dir / "output"
    recovery_path = attempt_dir / "recovery.md"
    input_path.write_text("{}\n", encoding="utf-8")
    prompt_path.write_text("prompt", encoding="utf-8")
    recovery_path.write_text("none", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="commit",
        stage_kind="procedural",
        attempt_dir=attempt_dir,
        artifacts={
            "input": input_path,
            "output": output_path,
            "prompt": prompt_path,
            "recovery": recovery_path,
        },
    )
    return output_path


def dispatch_context(
    manifest: RunManifest,
    issue_index: int,
    issue_file: Path,
    output_file: Path,
    *,
    config: Config | None = None,
) -> StageDispatchContext:
    return StageDispatchContext(
        config=make_config(issue_file) if config is None else config,
        log=LogWriter(output_file.parent / "jeeves.log"),
        tmp_dir=manifest.artifact_dir,
        issue_work_context=local_issue_work_context(issue_file),
        issue_title="Add automatic commit stage after clean review",
        issue_heading="# Issue 130: Add automatic commit stage after clean review",
        issue_file=issue_file,
        manifest=manifest,
        issue_index=issue_index,
        iteration_number=1,
        stage_name="commit",
        attempt_number=1,
        output_file=output_file,
        observer=NO_OP_HARNESS_OBSERVER,
    )


def test_pipeline_includes_commit_stage_after_review() -> None:
    assert [stage.name for stage in pipeline_stages()] == [
        "implementation",
        "quality_gates",
        "review",
        "commit",
    ]


def test_commit_stage_creates_commit_after_clean_review(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task complete\n"
    )
    manifest, issue_index, issue_file, base_commit = prepare_manifest(
        repo, artifact_dir, issue_text
    )
    record_completed_prior_stages(manifest, issue_index, artifact_dir, base_commit)
    (repo / "README.md").write_text("# repo\n\ncommit stage\n", encoding="utf-8")
    output_file = start_commit_stage(manifest, issue_index, artifact_dir)

    report = run_commit_stage(
        dispatch_context(manifest, issue_index, issue_file, output_file)
    )

    commit_hash = git(repo, "rev-parse", "HEAD")
    assert report == f"Procedural stage completed: commit {commit_hash}"
    assert git(repo, "status", "--porcelain") == ""
    issue_entry = manifest.selected_issues[issue_index]
    assert issue_entry["commit_hash"] == commit_hash
    assert issue_entry["commit_branch"] == "main"
    assert issue_entry["commit_changed_files"] == ["README.md"]
    assert "Jeeves-Task:" in git(repo, "log", "-1", "--pretty=%B")
    assert issue_entry["commit_artifact_paths"]


def test_commit_stage_refuses_open_review_notices(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] [Review note] Fix review finding\n"
    )
    manifest, issue_index, issue_file, base_commit = prepare_manifest(
        repo, artifact_dir, issue_text
    )
    record_completed_prior_stages(manifest, issue_index, artifact_dir, base_commit)
    (repo / "README.md").write_text("# repo\n\nblocked\n", encoding="utf-8")
    output_file = start_commit_stage(manifest, issue_index, artifact_dir)

    with pytest.raises(JeevesExit) as exc_info:
        run_commit_stage(
            dispatch_context(manifest, issue_index, issue_file, output_file)
        )

    assert exc_info.value.details.classification == "commit_blocked_by_review"
    assert git(repo, "rev-parse", "HEAD") == base_commit


def test_commit_stage_refuses_unrelated_dirty_change(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task complete\n"
    )
    manifest, issue_index, issue_file, base_commit = prepare_manifest(
        repo, artifact_dir, issue_text
    )
    record_completed_prior_stages(manifest, issue_index, artifact_dir, base_commit)
    (repo / "README.md").write_text("# repo\n\nowned\n", encoding="utf-8")
    (repo / "UNRELATED.md").write_text("dirty\n", encoding="utf-8")
    output_file = start_commit_stage(manifest, issue_index, artifact_dir)

    with pytest.raises(JeevesExit) as exc_info:
        run_commit_stage(
            dispatch_context(manifest, issue_index, issue_file, output_file)
        )

    assert exc_info.value.details.classification == "unexpected_worktree_changes"
    assert "UNRELATED.md" in exc_info.value.details.message
    assert git(repo, "rev-parse", "HEAD") == base_commit


def test_commit_stage_ignores_background_issue_doc_changes(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    issues_dir = repo / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    issue_file = issues_dir / "130-commit.md"
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task complete\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    base_commit = git(repo, "rev-parse", "HEAD")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add automatic commit stage after clean review",
        issue_heading="# Issue 130: Add automatic commit stage after clean review",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=base_commit,
        base_branch="main",
        base_commit=base_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    record_completed_prior_stages(manifest, issue_index, artifact_dir, base_commit)

    background_issue = issues_dir / "131-background-task.md"
    background_issue.write_text(
        "# Issue 131: Backlog task\n- **Status**: Open\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        "# repo\n\ncommit stage with background\n", encoding="utf-8"
    )
    output_file = start_commit_stage(manifest, issue_index, artifact_dir)
    stage_config = Config(
        issue_source=IssueSourceConfig(issues_file=None, issues_dir=issues_dir),
        runtime=RuntimeConfig(iterations=1, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    report = run_commit_stage(
        dispatch_context(
            manifest,
            issue_index,
            issue_file,
            output_file,
            config=stage_config,
        )
    )

    commit_hash = git(repo, "rev-parse", "HEAD")
    assert report.startswith("Procedural stage completed: commit ")
    assert report.endswith(commit_hash)
    assert (
        git(repo, "status", "--porcelain").strip()
        == "?? docs/issues/131-background-task.md"
    )
    assert (
        git(
            repo,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "HEAD",
        )
        == "README.md"
    )


def test_commit_stage_resume_records_existing_head_commit(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task complete\n"
    )
    manifest, issue_index, issue_file, base_commit = prepare_manifest(
        repo, artifact_dir, issue_text
    )
    record_completed_prior_stages(manifest, issue_index, artifact_dir, base_commit)
    (repo / "README.md").write_text("# repo\n\nresume\n", encoding="utf-8")
    output_file = start_commit_stage(manifest, issue_index, artifact_dir)
    context = dispatch_context(manifest, issue_index, issue_file, output_file)
    message_path = artifact_dir / "manual-message.txt"
    message_path.write_text(
        build_commit_message(context, ("README.md",)), encoding="utf-8"
    )
    git(repo, "add", "README.md")
    git(repo, "commit", "-F", str(message_path))
    existing_head = git(repo, "rev-parse", "HEAD")

    report = run_commit_stage(context)

    assert (
        report == f"Procedural stage completed: commit already created {existing_head}"
    )
    assert git(repo, "rev-parse", "HEAD") == existing_head
    assert git(repo, "rev-list", "--count", f"{base_commit}..HEAD") == "1"
    assert manifest.selected_issues[issue_index]["commit_hash"] == existing_head
