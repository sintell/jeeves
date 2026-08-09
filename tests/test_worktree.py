from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
    WorktreeConfig,
)
from jeeves_core.core.errors import JeevesExit
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER
from jeeves_core.core.reports import ImplementationReport, UsageTotals
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.contexts import (
    IssueExecutionContext,
    ObserverIssueContext,
    ObserverRuntimeContext,
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.issue_work import IssueWorkContext, local_issue_work_context
from jeeves_core.execution.iteration import run_selected_iteration
from jeeves_core.execution.loop import (
    build_git_runtime,
    find_next_issue_for_execution,
    issue_lock_manager,
    resolve_issue_work_context,
    run_iteration,
    validate_resume_plan,
)
from jeeves_core.execution.resume import stage_index_by_name
from jeeves_core.execution.worktree import (
    cleanup_worktree_execution,
    prepare_worktree_execution,
)
from jeeves_core.issues.acceptance import AcceptanceCriterionRecord
from jeeves_core.issues.identity import issue_identity_key
from jeeves_core.issues.locks import IssueLockOwner
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.issues.parsing import parse_issue_text
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        check=True,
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


def test_run_iteration_commits_dirty_owned_implementation_changes(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "130-commit-stage.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = (
        "# Issue 130: Add automatic commit stage after clean review\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Task complete\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    base_commit = git(repo, "rev-parse", "HEAD")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(iterations=1, debug=False, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )

    class DirtyImplementationBackend:
        def __init__(self) -> None:
            self.requests: list[AgentRequest] = []

        def run(self, request: AgentRequest) -> AgentResult:
            self.requests.append(request)
            if request.report_prefixes == ("Implemented issue",):
                (request.cwd / "README.md").write_text(
                    "# repo\n\ncommitted by stage\n", encoding="utf-8"
                )
                report = "\n".join(
                    [
                        (
                            "Implemented issue: Add automatic commit stage after "
                            "clean review"
                        ),
                        "Branch: main",
                        "Changed files: README.md",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Add automatic commit stage after clean review",
                        f"Base commit: {base_commit}",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=5),
                elapsed_seconds=0.1,
            )

    backend = DirtyImplementationBackend()
    previous_cwd = Path.cwd()
    try:
        import os

        os.chdir(repo)
        with LogWriter(tmp_path / "jeeves.log") as log:
            assert run_iteration(
                config,
                log,
                artifact_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest,
                issue_lifecycle=IssueLifecycle(),
            )
    finally:
        import os

        os.chdir(previous_cwd)

    issue_entry = json.loads(manifest.path.read_text(encoding="utf-8"))[
        "selected_issues"
    ][0]
    assert [request.report_prefixes for request in backend.requests] == [
        ("Implemented issue",),
        ("Reviewed issue",),
    ]
    assert [stage["stage_name"] for stage in issue_entry["stages"]] == [
        "implementation",
        "quality_gates",
        "review",
        "commit",
    ]
    assert issue_entry["implementation_changed_files"] == ["README.md"]
    assert issue_entry["commit_hash"] == git(repo, "rev-parse", "HEAD")
    assert issue_entry["commit_changed_files"] == ["README.md"]
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "rev-list", "--count", f"{base_commit}..HEAD") == "1"


def test_run_iteration_ignores_background_issue_docs_keeps_selected_owned(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issues_dir = repo / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    issue_file = issues_dir / "130-active-task.md"
    issue_text = (
        "# Issue 130: Keep active issue doc task-owned\n"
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
    config = Config(
        issue_source=IssueSourceConfig(issues_file=None, issues_dir=issues_dir),
        runtime=RuntimeConfig(iterations=1, debug=False, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )
    background_issue = issues_dir / "131-background-task.md"

    class BackgroundIssueBackend:
        def __init__(self) -> None:
            self.requests: list[AgentRequest] = []

        def run(self, request: AgentRequest) -> AgentResult:
            self.requests.append(request)
            if request.report_prefixes == ("Implemented issue",):
                (request.cwd / "README.md").write_text(
                    "# repo\n\nactive task\n", encoding="utf-8"
                )
                issue_file.write_text(
                    issue_text + "- **Results**: Active task updated own issue doc.\n",
                    encoding="utf-8",
                )
                background_issue.write_text(
                    "# Issue 131: Fresh backlog task\n"
                    "- **Status**: Open\n"
                    "- **Acceptance criteria**:\n"
                    "  - [ ] Pick me next\n",
                    encoding="utf-8",
                )
                report = "\n".join(
                    [
                        "Implemented issue: Keep active issue doc task-owned",
                        "Branch: main",
                        "Changed files: README.md, docs/issues/130-active-task.md",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Keep active issue doc task-owned",
                        f"Base commit: {base_commit}",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=5),
                elapsed_seconds=0.1,
            )

    backend = BackgroundIssueBackend()
    previous_cwd = Path.cwd()
    try:
        import os

        os.chdir(repo)
        with LogWriter(tmp_path / "jeeves.log") as log:
            assert run_iteration(
                config,
                log,
                artifact_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest,
                issue_lifecycle=IssueLifecycle(),
            )
    finally:
        import os

        os.chdir(previous_cwd)

    issue_entry = json.loads(manifest.path.read_text(encoding="utf-8"))[
        "selected_issues"
    ][0]
    assert [request.report_prefixes for request in backend.requests] == [
        ("Implemented issue",),
        ("Reviewed issue",),
    ]
    assert issue_entry["implementation_changed_files"] == [
        "README.md",
        "docs/issues/130-active-task.md",
    ]
    assert issue_entry["commit_changed_files"] == [
        "README.md",
        "docs/issues/130-active-task.md",
    ]
    assert git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == (
        "README.md\ndocs/issues/130-active-task.md"
    )
    assert git(repo, "status", "--porcelain").splitlines() == [
        "?? docs/issues/131-background-task.md"
    ]

    manager = issue_lock_manager(repo)
    owner = IssueLockOwner.for_run(
        run_id="run-select-next",
        artifact_path=tmp_path / "next-manifest.json",
    )
    selection = find_next_issue_for_execution(
        config,
        lock_manager=manager,
        lock_owner=owner,
        repository_root=repo,
        manifest=manifest,
    )

    assert selection is not None
    assert selection.issue_file == background_issue
    assert selection.text.startswith("# Issue 131: Fresh backlog task\n")
    assert selection.lock is not None
    manager.release(selection.lock)


def test_find_next_issue_for_execution_skips_manifest_completed_issue(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text(
        "# Issue 130: Repeat me\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Source checkbox still open\n"
        "\n"
        "# Issue 131: Next issue\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Run next\n",
        encoding="utf-8",
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Repeat me",
        issue_heading="# Issue 130: Repeat me",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        acceptance_records=(
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="Source checkbox still open",
                checked=True,
                kind="implementation",
                origin="model_update",
            ),
        ),
    )
    manifest.record_issue_state(issue_index, "commit_done")
    manager = issue_lock_manager(tmp_path)
    owner = IssueLockOwner.for_run(
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )

    selection = find_next_issue_for_execution(
        Config(
            issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
            runtime=RuntimeConfig(iterations=1),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        ),
        lock_manager=manager,
        lock_owner=owner,
        repository_root=tmp_path,
        manifest=manifest,
    )

    assert selection is not None
    assert selection.text.startswith("# Issue 131: Next issue")
    assert selection.lock is not None
    manager.release(selection.lock)


def test_prepare_worktree_execution_creates_reuses_and_cleans_deterministic_path(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    worktree_root = tmp_path / "worktrees"
    base_ref = git(repo, "rev-parse", "HEAD")

    execution = prepare_worktree_execution(
        worktree_config=WorktreeConfig(root_dir=worktree_root, cleanup=True),
        original_cwd=repo,
        repository_root=repo,
        issue_heading="# Issue 29: Add isolated git worktree execution",
        base_ref=base_ref,
    )

    assert execution.created is True
    assert execution.branch == "issue-029-add-isolated-git-worktree-execution"
    assert execution.worktree_path == (
        worktree_root / "issue-029-add-isolated-git-worktree-execution"
    )
    assert git(execution.execution_cwd, "branch", "--show-current") == execution.branch

    reused = prepare_worktree_execution(
        worktree_config=WorktreeConfig(root_dir=worktree_root, cleanup=True),
        original_cwd=repo,
        repository_root=repo,
        issue_heading="# Issue 29: Add isolated git worktree execution",
        base_ref=base_ref,
    )

    assert reused.created is False
    assert reused.execution_cwd == execution.execution_cwd

    cleanup_worktree_execution(reused)
    assert not execution.execution_cwd.exists()


def test_resolve_issue_work_context_keeps_external_workfile_outside_worktree(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    worktree_root = tmp_path / "worktrees"
    external_workfile = tmp_path / "artifacts" / "087.md"
    external_workfile.parent.mkdir(parents=True)
    external_workfile.write_text("# Issue 87: External\n", encoding="utf-8")
    execution = prepare_worktree_execution(
        worktree_config=WorktreeConfig(root_dir=worktree_root, cleanup=True),
        original_cwd=repo,
        repository_root=repo,
        issue_heading="# Issue 87: External workfile",
        base_ref=git(repo, "rev-parse", "HEAD"),
    )

    resolved_context, original_issue_file = resolve_issue_work_context(
        IssueWorkContext(
            provider_type="github",
            source_display_ref="github:org/repo#87",
            editable_workfile=external_workfile,
            source_issue_file=None,
        ),
        execution,
    )

    assert resolved_context.editable_workfile == external_workfile.resolve()
    assert original_issue_file is None
    cleanup_worktree_execution(execution)


def test_run_iteration_uses_isolated_worktree_and_records_context(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "029-add-isolated-git-worktree-execution.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = (
        "# Issue 29: Add isolated git worktree execution\n"
        "- **Status**: Open\n"
        "- **Action plan**:\n"
        "- **Results**:\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] placeholder\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    base_ref = git(repo, "rev-parse", "HEAD")

    worktree_root = tmp_path / "worktrees"
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            debug=False,
            keep_temp=True,
            worktree=WorktreeConfig(root_dir=worktree_root, cleanup=False),
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )

    class CommittingBackend:
        def __init__(self) -> None:
            self.requests: list[AgentRequest] = []

        def run(self, request: AgentRequest) -> AgentResult:
            self.requests.append(request)
            worktree_issue_file = request.cwd / "docs" / "issues" / issue_file.name
            if len(self.requests) == 1:
                worktree_issue_file.write_text(
                    worktree_issue_file.read_text(encoding="utf-8").replace(
                        "- **Results**:\n",
                        "- **Results**: Updated inside isolated worktree.\n",
                    ),
                    encoding="utf-8",
                )
                branch = git(request.cwd, "branch", "--show-current")
                report = "\n".join(
                    [
                        "Implemented issue: Add isolated git worktree execution",
                        f"Branch: {branch}",
                        f"Changed files: docs/issues/{issue_file.name}",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Add isolated git worktree execution",
                        f"Base commit: {base_ref}",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=5),
                elapsed_seconds=0.1,
            )

    backend = CommittingBackend()
    original_issue_text = issue_file.read_text(encoding="utf-8")

    previous_cwd = Path.cwd()
    try:
        subprocess.run(["pwd"], check=True, capture_output=True, text=True, cwd=repo)
        import os

        os.chdir(repo)
        with LogWriter(tmp_path / "jeeves.log") as log:
            with pytest.raises(JeevesExit) as exc_info:
                run_iteration(
                    config,
                    log,
                    artifact_dir,
                    backend,
                    1,
                    issue_file,
                    issue_text,
                    manifest,
                )
    finally:
        import os

        os.chdir(previous_cwd)

    expected_worktree = worktree_root / "issue-029-add-isolated-git-worktree-execution"
    worktree_issue_text = (
        expected_worktree / "docs" / "issues" / issue_file.name
    ).read_text(encoding="utf-8")
    manifest_data = json.loads(manifest.path.read_text(encoding="utf-8"))
    issue_entry = manifest_data["selected_issues"][0]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")

    assert backend.requests
    assert all(request.cwd == expected_worktree for request in backend.requests)
    assert issue_file.read_text(encoding="utf-8") == original_issue_text
    assert "Updated inside isolated worktree." in worktree_issue_text
    assert manifest_data["cwd"] == str(repo.resolve())
    assert manifest_data["execution_cwd"] == str(expected_worktree.resolve())
    assert issue_entry["base_branch"] == "main"
    assert issue_entry["base_commit"] == base_ref
    assert (
        issue_entry["worktree_branch"]
        == "issue-029-add-isolated-git-worktree-execution"
    )
    assert issue_entry["implementation_changed_files"] == [
        "docs/issues/029-add-isolated-git-worktree-execution.md"
    ]
    assert exc_info.value.details.classification == (
        "acceptance_state_incomplete_before_review"
    )
    assert issue_entry["original_issue_file"].endswith(
        "docs/issues/029-add-isolated-git-worktree-execution.md"
    )
    assert issue_entry["issue_id"] == issue_identity_key(
        issue_file, "Add isolated git worktree execution"
    )
    assert issue_entry["execution_issue_file"].endswith(
        "docs/issues/029-add-isolated-git-worktree-execution.md"
    )
    assert f"Original cwd: {repo.resolve()}" in log_text
    assert f"Execution cwd: {expected_worktree.resolve()}" in log_text


def test_worktree_selection_skips_issue_completed_on_existing_branch(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issues_dir = repo / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    issue_83 = issues_dir / "083-model-pluggable-issue-provider-contract.md"
    issue_84 = issues_dir / "084-convert-local-markdown-issues-to-provider.md"
    issue_83.write_text(
        "# Issue 83: Model pluggable issue provider contract\n"
        "\n"
        "- **Status**: Open\n"
        "- **Priority**: Next\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Model provider contract\n",
        encoding="utf-8",
    )
    issue_84.write_text(
        "# Issue 84: Convert local Markdown issues to provider\n"
        "\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Convert local issues\n",
        encoding="utf-8",
    )
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add provider issues")

    worktree_root = tmp_path / "worktrees"
    branch = "issue-083-model-pluggable-issue-provider-contract"
    worktree_path = worktree_root / branch
    git(repo, "worktree", "add", "-b", branch, str(worktree_path), "HEAD")
    worktree_issue_83 = worktree_path / "docs" / "issues" / issue_83.name
    worktree_issue_83.write_text(
        "# Issue 83: Model pluggable issue provider contract\n"
        "\n"
        "- **Status**: Closed\n"
        "- **Priority**: Next\n"
        "- **Results**: Completed in isolated worktree.\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Model provider contract\n",
        encoding="utf-8",
    )
    git(worktree_path, "add", str(worktree_issue_83))
    git(worktree_path, "commit", "-m", "complete issue 83")

    config = Config(
        issue_source=IssueSourceConfig(issues_file=None, issues_dir=issues_dir),
        runtime=RuntimeConfig(
            worktree=WorktreeConfig(root_dir=worktree_root),
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    manager = issue_lock_manager(repo)
    owner = IssueLockOwner.for_run(
        run_id="run-with-worktree",
        artifact_path=tmp_path / "manifest-with-worktree.json",
    )

    selection = find_next_issue_for_execution(
        config,
        lock_manager=manager,
        lock_owner=owner,
        repository_root=repo,
    )

    assert selection is not None
    assert selection.issue_file == issue_84
    assert selection.lock is not None
    manager.release(selection.lock)

    git(repo, "worktree", "remove", str(worktree_path))
    owner = IssueLockOwner.for_run(
        run_id="run-after-cleanup",
        artifact_path=tmp_path / "manifest-after-cleanup.json",
    )

    selection = find_next_issue_for_execution(
        config,
        lock_manager=manager,
        lock_owner=owner,
        repository_root=repo,
    )

    assert selection is not None
    assert selection.issue_file == issue_84


def test_run_iteration_refuses_dirty_worktree_before_task_start(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "128-clean-tree.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = (
        "# Issue 128: Clean tree\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Refuse dirty tree\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    (repo / "README.md").write_text("# dirty repo\n", encoding="utf-8")

    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(iterations=1, debug=False, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=repo,
        execution_cwd=repo,
        command_line_inputs=[],
        repository_root=repo,
    )

    class UnexpectedBackend:
        def __init__(self) -> None:
            self.called = False

        def run(self, request: AgentRequest) -> AgentResult:
            self.called = True
            raise AssertionError(f"backend must not run for dirty tree: {request}")

    backend = UnexpectedBackend()
    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as exc_info:
            run_iteration(
                config,
                log,
                artifact_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest,
            )

    assert exc_info.value.details.classification == "dirty_worktree"
    assert "README.md" in exc_info.value.details.message
    assert " M README.md" in exc_info.value.details.message
    assert backend.called is False


def test_validate_resume_plan_tolerates_background_issue_doc_churn(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issues_dir = repo / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    issue_file = issues_dir / "130-resume.md"
    issue_text = (
        "# Issue 130: Resume with background issue docs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task complete\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    base_commit = git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("# repo\n\nresume change\n", encoding="utf-8")
    background_issue = issues_dir / "131-resume-background.md"
    background_issue.write_text(
        "# Issue 131: Resume backlog\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume should tolerate me\n",
        encoding="utf-8",
    )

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
        issue_title="Resume with background issue docs",
        issue_heading="# Issue 130: Resume with background issue docs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=base_commit,
        base_branch="main",
        base_commit=base_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    manifest.selected_issues[issue_index]["implementation_branch"] = "main"
    manifest.selected_issues[issue_index]["implementation_commit"] = base_commit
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
            issue_title="Resume with background issue docs",
            branch="main",
            changed_files="README.md",
            quality_gates="none",
            assumptions="none",
            follow_up="none",
        ),
        usage=UsageTotals(),
        elapsed_seconds=0.0,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    manifest.record_implementation_changed_files(
        issue_index,
        changed_files=("README.md",),
        base_commit=base_commit,
    )

    plan = validate_resume_plan(
        Config(
            issue_source=IssueSourceConfig(issues_file=None, issues_dir=issues_dir),
            runtime=RuntimeConfig(iterations=1, debug=False, keep_temp=True),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        ),
        manifest,
    )

    assert plan.issue_file == issue_file
    assert plan.resume_state == "implementation_done"


def test_advance_cycle_allows_owned_issue_file_dirty_before_next_implementation(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "129-follow-up.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = (
        "# Issue 129: Follow up cycle\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task\n"
        "  - [ ] [Review note] Follow up in another cycle\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    head_commit = git(repo, "rev-parse", "HEAD")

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
        issue_title="Follow up cycle",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=head_commit,
        base_branch="main",
        base_commit=head_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
        max_issue_cycles=2,
    )
    manifest.selected_issues[issue_index]["implementation_branch"] = "main"
    manifest.selected_issues[issue_index]["implementation_commit"] = head_commit
    manifest.record_issue_state(issue_index, "review_done")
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
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )
    issue_file.write_text(
        issue_text + "- **Results**: Review requested another cycle.\n",
        encoding="utf-8",
    )
    review_issue_snapshot = artifact_dir / "review-issue_workfile.md"
    review_issue_snapshot.write_text(
        issue_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name="review",
        artifact_name="issue_workfile",
        artifact_path=review_issue_snapshot,
    )

    class StopAfterImplementationBackend:
        def __init__(self) -> None:
            self.calls = 0

        def run(self, request: AgentRequest) -> AgentResult:
            self.calls += 1
            if self.calls == 1:
                return AgentResult(
                    report=(
                        "Implemented issue: Follow up cycle\n"
                        "Branch: main\n"
                        f"Changed files: {head_commit}\n"
                        "Quality gates: not run\n"
                        "Assumptions: none\n"
                        "Follow-up: none"
                    ),
                    usage=UsageTotals(total_tokens=1),
                    elapsed_seconds=0.1,
                    returncode=0,
                )
            if self.calls == 2:
                return AgentResult(
                    report=(
                        "Reviewed issue: Follow up cycle\n"
                        f"Base commit: {head_commit}\n"
                        "Findings: none\n"
                        "Review notes: none"
                    ),
                    usage=UsageTotals(total_tokens=1),
                    elapsed_seconds=0.1,
                    returncode=0,
                )
            raise AssertionError(f"unexpected extra backend call: {request}")

    backend = StopAfterImplementationBackend()
    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as exc_info:
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=Config(
                            issue_source=IssueSourceConfig(
                                issues_file=issue_file,
                                issues_dir=None,
                            ),
                                runtime=RuntimeConfig(
                                    iterations=1,
                                    debug=False,
                                    keep_temp=True,
                                    max_issue_cycles=2,
                                ),
                            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
                        ),
                        log=log,
                        tmp_dir=artifact_dir,
                        backend=backend,
                            issue=IssueExecutionContext(
                                iteration_number=1,
                                manifest=manifest,
                                issue_index=issue_index,
                                issue=ObserverIssueContext(
                                    issue_file=issue_file,
                                    issue_work_context=local_issue_work_context(issue_file),
                                    issue_title="Follow up cycle",
                                    issue_heading="# Issue 129: Follow up cycle",
                                    original_issue_file=issue_file,
                                    execution_issue_file=issue_file,
                                ),
                            ),
                        git=build_git_runtime(),
                        runtime=ObserverRuntimeContext(
                            observer=NO_OP_HARNESS_OBSERVER,
                            emit_failure_event=lambda *_args, **_kwargs: None,
                            emit_interruption_event=lambda *_args, **_kwargs: None,
                        ),
                    ),
                    issue_text=issue_file.read_text(encoding="utf-8"),
                    start_stage_index=0,
                    state_before_resume="review_done",
                    issue_lifecycle=IssueLifecycle(),
                    post_review_action="advance_cycle",
                    post_review_target_cycle=2,
                    provider_request_error_message=lambda *_args: "provider error",
                    stage_index_by_name=stage_index_by_name,
                )
            )

    assert backend.calls == 2
    assert exc_info.value.details.classification == "issue_cycle_limit_reached"


def test_advance_cycle_refuses_manual_issue_file_dirty_before_next_implementation(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "130-follow-up-manual.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = (
        "# Issue 130: Follow up cycle manual edit\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Base task\n"
        "  - [ ] [Review note] Follow up in another cycle\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    head_commit = git(repo, "rev-parse", "HEAD")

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
        issue_title="Follow up cycle manual edit",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=head_commit,
        base_branch="main",
        base_commit=head_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
        max_issue_cycles=3,
    )
    manifest.selected_issues[issue_index]["implementation_branch"] = "main"
    manifest.selected_issues[issue_index]["implementation_commit"] = head_commit
    manifest.record_issue_state(issue_index, "review_done")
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
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )
    issue_file.write_text(
        issue_text + "- **Results**: Review requested another cycle.\n",
        encoding="utf-8",
    )
    review_issue_snapshot = artifact_dir / "review-issue_workfile.md"
    review_issue_snapshot.write_text(
        issue_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name="review",
        artifact_name="issue_workfile",
        artifact_path=review_issue_snapshot,
    )
    issue_file.write_text(
        issue_file.read_text(encoding="utf-8") + "Manual note outside harness.\n",
        encoding="utf-8",
    )

    class UnexpectedBackend:
        def __init__(self) -> None:
            self.called = False

        def run(self, request: AgentRequest) -> AgentResult:
            self.called = True
            raise AssertionError(
                f"backend must not run for manual dirty issue file: {request}"
            )

    backend = UnexpectedBackend()
    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as exc_info:
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=Config(
                            issue_source=IssueSourceConfig(
                                issues_file=issue_file,
                                issues_dir=None,
                            ),
                            runtime=RuntimeConfig(
                                iterations=1,
                                debug=False,
                                keep_temp=True,
                                max_issue_cycles=3,
                            ),
                            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
                        ),
                        log=log,
                        tmp_dir=artifact_dir,
                        backend=backend,
                        issue=IssueExecutionContext(
                            iteration_number=1,
                            manifest=manifest,
                            issue_index=issue_index,
                            issue=ObserverIssueContext(
                                issue_file=issue_file,
                                issue_work_context=local_issue_work_context(issue_file),
                                issue_title="Follow up cycle manual edit",
                                issue_heading=(
                                    "# Issue 130: Follow up cycle manual edit"
                                ),
                                original_issue_file=issue_file,
                                execution_issue_file=issue_file,
                            ),
                        ),
                        git=build_git_runtime(),
                        runtime=ObserverRuntimeContext(
                            observer=NO_OP_HARNESS_OBSERVER,
                            emit_failure_event=lambda *_args, **_kwargs: None,
                            emit_interruption_event=lambda *_args, **_kwargs: None,
                        ),
                    ),
                    issue_text=issue_file.read_text(encoding="utf-8"),
                    start_stage_index=0,
                    state_before_resume="review_done",
                    issue_lifecycle=IssueLifecycle(),
                    post_review_action="advance_cycle",
                    post_review_target_cycle=2,
                    provider_request_error_message=lambda *_args: "provider error",
                    stage_index_by_name=stage_index_by_name,
                )
            )

    assert backend.called is False
    assert exc_info.value.details.classification == "dirty_worktree"
    assert "git worktree dirty before implementation" in exc_info.value.details.message
