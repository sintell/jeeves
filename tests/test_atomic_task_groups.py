from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import cast

import pytest

from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.errors import JeevesExit
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution import iteration_support as iteration_support_module
from jeeves_core.execution.agent.types import AgentBackend, AgentRequest, AgentResult
from jeeves_core.execution.contexts import (
    IssueExecutionContext,
    ObserverIssueContext,
    ObserverRuntimeContext,
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.iteration import run_selected_iteration
from jeeves_core.execution.loop import (
    build_git_runtime,
    provider_request_error_message,
    resume_iteration,
)
from jeeves_core.execution.planning_mcp import ManifestPlanningStateService
from jeeves_core.execution.quality_gates import InterruptedRunError
from jeeves_core.execution.resume import stage_index_by_name
from jeeves_core.issues.models import CompletionPublication, IssueLifecycle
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


def make_config(
    issue_file: Path,
    *,
    planning_enabled: bool,
    max_issue_cycles: int,
    publish_result: bool = False,
) -> Config:
    return Config(
        issue_source=IssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            publish_result=publish_result,
        ),
        runtime=RuntimeConfig(
            iterations=1,
            debug=False,
            keep_temp=True,
            planning_enabled=planning_enabled,
            max_issue_cycles=max_issue_cycles,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


def parent_issue_text() -> str:
    return (
        "# Issue 133: Execute atomic task groups through pipeline\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Parent task planned.\n"
    )


def prepare_issue_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    repo = init_repo(tmp_path)
    issue_file = repo / "docs" / "issues" / "133-task-groups.md"
    issue_file.parent.mkdir(parents=True)
    issue_text = parent_issue_text()
    issue_file.write_text(issue_text, encoding="utf-8")
    git(repo, "add", "docs/issues")
    git(repo, "commit", "-m", "add issue")
    return repo, issue_file, issue_text, git(repo, "rev-parse", "HEAD")


def prepare_manifest(
    tmp_path: Path, *, max_issue_cycles: int = 2
) -> tuple[Config, RunManifest, int, Path, str, Path]:
    repo, issue_file, issue_text, base_commit = prepare_issue_repo(tmp_path)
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
        issue_title="Execute atomic task groups through pipeline",
        issue_heading="# Issue 133: Execute atomic task groups through pipeline",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=base_commit,
        base_branch="main",
        base_commit=base_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
        max_issue_cycles=max_issue_cycles,
    )
    config = make_config(
        issue_file,
        planning_enabled=False,
        max_issue_cycles=max_issue_cycles,
        publish_result=True,
    )
    return config, manifest, issue_index, issue_file, issue_text, repo


def plan_two_tasks(
    manifest: RunManifest, issue_index: int, issue_text: str
) -> tuple[Path, Path]:
    planner = ManifestPlanningStateService(manifest, issue_index, issue_text)
    task_one = planner.register_task(
        title="Task one",
        body="Implement the first atomic task.",
        rationale="Needed before task two.",
        acceptance_criteria=["Task one complete."],
        order=1,
    )
    task_two = planner.register_task(
        title="Task two",
        body="Implement the second atomic task.",
        rationale="Runs after task one commit.",
        acceptance_criteria=["Task two complete."],
        order=2,
    )
    return (
        manifest.artifact_dir / Path(str(task_one["workfile"])),
        manifest.artifact_dir / Path(str(task_two["workfile"])),
    )


def run_group_iteration(
    *,
    config: Config,
    manifest: RunManifest,
    issue_index: int,
    issue_file: Path,
    issue_text: str,
    backend: AgentBackend,
    lifecycle: IssueLifecycle | None = None,
) -> None:
    observer_issue = ObserverIssueContext(
        issue_file=issue_file,
        issue_work_context=local_issue_work_context(issue_file),
        issue_title="Execute atomic task groups through pipeline",
        issue_heading="# Issue 133: Execute atomic task groups through pipeline",
        original_issue_file=None,
        execution_issue_file=issue_file,
    )
    previous_cwd = Path.cwd()
    try:
        os.chdir(manifest.execution_cwd)
        with LogWriter(manifest.artifact_dir / "jeeves.log") as log:
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=config,
                        log=log,
                        tmp_dir=manifest.artifact_dir,
                        backend=backend,
                        issue=IssueExecutionContext(
                            iteration_number=1,
                            manifest=manifest,
                            issue_index=issue_index,
                            issue=observer_issue,
                        ),
                        git=build_git_runtime(),
                        runtime=ObserverRuntimeContext(observer=NO_OP_HARNESS_OBSERVER),
                    ),
                    issue_text=issue_text,
                    start_stage_index=0,
                    state_before_resume=None,
                    issue_lifecycle=lifecycle,
                    post_review_action=None,
                    post_review_target_cycle=None,
                    provider_request_error_message=provider_request_error_message,
                    stage_index_by_name=stage_index_by_name,
                )
            )
    finally:
        os.chdir(previous_cwd)


class PlannedGroupBackend:
    def __init__(
        self,
        *,
        task_one_workfile: Path,
        task_two_workfile: Path,
        retry_task_one: bool = False,
        interrupt_on_task_two_once: bool = False,
        interrupt_on_task_two_review_once: bool = False,
    ) -> None:
        self.task_one_workfile = task_one_workfile
        self.task_two_workfile = task_two_workfile
        self.retry_task_one = retry_task_one
        self.interrupt_on_task_two_once = interrupt_on_task_two_once
        self.interrupt_on_task_two_review_once = interrupt_on_task_two_review_once
        self.interrupted = False
        self.implementation_order: list[str] = []

    def run(self, request: AgentRequest) -> AgentResult:
        prompt = request.prompt
        if request.report_prefixes == ("Implemented issue",):
            if "# Task one" in prompt:
                return self._implement_task_one(request.cwd)
            if "# Task two" in prompt:
                if self.interrupt_on_task_two_once and not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt
                return self._implement_task_two(request.cwd)
        if request.report_prefixes == ("Reviewed issue",):
            title = "Task one" if "# Task one" in prompt else "Task two"
            if (
                title == "Task two"
                and self.interrupt_on_task_two_review_once
                and not self.interrupted
            ):
                self.interrupted = True
                raise KeyboardInterrupt
            report = "\n".join(
                [
                    f"Reviewed issue: {title}",
                    f"Base commit: {git(request.cwd, 'rev-parse', 'HEAD')}",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.1,
            )
        raise AssertionError(f"unexpected request: {request.report_prefixes}")

    def _implement_task_one(self, repo: Path) -> AgentResult:
        self.implementation_order.append("task-one")
        attempt = self.implementation_order.count("task-one")
        (repo / "task-one.txt").write_text(
            f"task one attempt {attempt}\n", encoding="utf-8"
        )
        checked = not self.retry_task_one or attempt > 1
        self.task_one_workfile.write_text(
            "# Task one\n\nImplement the first atomic task.\n\n"
            "- **Acceptance criteria**:\n"
            f"  - [{'x' if checked else ' '}] Task one complete.\n",
            encoding="utf-8",
        )
        report = "\n".join(
            [
                "Implemented issue: Task one",
                "Branch: main",
                "Changed files: task-one.txt",
                "Quality gates: none",
                "Assumptions: none",
                "Follow-up: none",
            ]
        )
        return AgentResult(
            returncode=0,
            report=report,
            usage=UsageTotals(total_tokens=4),
            elapsed_seconds=0.1,
        )

    def _implement_task_two(self, repo: Path) -> AgentResult:
        self.implementation_order.append("task-two")
        (repo / "task-two.txt").write_text("task two\n", encoding="utf-8")
        self.task_two_workfile.write_text(
            "# Task two\n\nImplement the second atomic task.\n\n"
            "- **Acceptance criteria**:\n"
            "  - [x] Task two complete.\n",
            encoding="utf-8",
        )
        report = "\n".join(
            [
                "Implemented issue: Task two",
                "Branch: main",
                "Changed files: task-two.txt",
                "Quality gates: none",
                "Assumptions: none",
                "Follow-up: none",
            ]
        )
        return AgentResult(
            returncode=0,
            report=report,
            usage=UsageTotals(total_tokens=4),
            elapsed_seconds=0.1,
        )


class SingleTaskBackend:
    def run(self, request: AgentRequest) -> AgentResult:
        if request.report_prefixes == ("Implemented issue",):
            (request.cwd / "single-task.txt").write_text(
                "single task\n", encoding="utf-8"
            )
            report = "\n".join(
                [
                    "Implemented issue: Execute atomic task groups through pipeline",
                    "Branch: main",
                    "Changed files: single-task.txt",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=4),
                elapsed_seconds=0.1,
            )
        if request.report_prefixes == ("Reviewed issue",):
            report = "\n".join(
                [
                    "Reviewed issue: Execute atomic task groups through pipeline",
                    f"Base commit: {git(request.cwd, 'rev-parse', 'HEAD')}",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.1,
            )
        raise AssertionError(f"unexpected request: {request.report_prefixes}")


def test_single_task_review_reload_interrupt_keeps_completed_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, manifest, issue_index, issue_file, issue_text, _repo = prepare_manifest(
        tmp_path
    )
    backend = SingleTaskBackend()
    load_calls: list[str] = []

    def interrupting_load_stage_issue_text(*args: object, **kwargs: object) -> str:
        stage = args[0]
        load_calls.append(getattr(stage, "name", "unknown"))
        raise InterruptedRunError(stage=getattr(stage, "name", None))

    monkeypatch.setattr(
        iteration_support_module,
        "load_stage_issue_text",
        interrupting_load_stage_issue_text,
    )

    with pytest.raises(InterruptedRunError) as exc_info:
        run_group_iteration(
            config=config,
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=issue_text,
            backend=backend,
            lifecycle=IssueLifecycle(),
        )

    implementation_stage = cast(
        dict[str, object],
        manifest.latest_stage_entry_for_cycle(issue_index, "implementation", 1),
    )
    quality_gates_stage = cast(
        dict[str, object],
        manifest.latest_stage_entry_for_cycle(issue_index, "quality_gates", 1),
    )

    assert exc_info.value.stage == "review"
    assert load_calls == ["review"]
    assert implementation_stage["status"] == "completed"
    assert quality_gates_stage["status"] == "completed"
    assert manifest.latest_stage_entry_for_cycle(issue_index, "review", 1) is None


def test_multi_task_group_executes_in_order_and_finalizes_once(tmp_path: Path) -> None:
    config, manifest, issue_index, issue_file, issue_text, repo = prepare_manifest(
        tmp_path
    )
    task_one_workfile, task_two_workfile = plan_two_tasks(
        manifest, issue_index, issue_text
    )
    publications: list[CompletionPublication] = []
    completions: list[str] = []
    backend = PlannedGroupBackend(
        task_one_workfile=task_one_workfile,
        task_two_workfile=task_two_workfile,
    )

    run_group_iteration(
        config=config,
        manifest=manifest,
        issue_index=issue_index,
        issue_file=issue_file,
        issue_text=issue_text,
        backend=backend,
        lifecycle=IssueLifecycle(
            complete=lambda: completions.append("done"),
            publish_result=lambda publication: publications.append(publication),
        ),
    )

    group = manifest.issue_group_model(issue_index)
    assert backend.implementation_order == ["task-one", "task-two"]
    assert git(repo, "rev-list", "--count", "HEAD~2..HEAD") == "2"
    assert completions == ["done"]
    assert len(publications) == 1
    assert [task.commit_metadata["commit_hash"] for task in group.atomic_tasks] != [
        None,
        None,
    ]


def test_review_retry_stays_on_current_task_before_advancing(tmp_path: Path) -> None:
    config, manifest, issue_index, issue_file, issue_text, repo = prepare_manifest(
        tmp_path, max_issue_cycles=2
    )
    task_one_workfile, task_two_workfile = plan_two_tasks(
        manifest, issue_index, issue_text
    )
    backend = PlannedGroupBackend(
        task_one_workfile=task_one_workfile,
        task_two_workfile=task_two_workfile,
        retry_task_one=True,
    )

    with pytest.raises(JeevesExit) as exc_info:
        run_group_iteration(
            config=config,
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=issue_text,
            backend=backend,
            lifecycle=IssueLifecycle(),
        )

    assert exc_info.value.details.classification == (
        "acceptance_state_incomplete_before_review"
    )
    assert backend.implementation_order == ["task-one"]
    assert git(repo, "rev-parse", "HEAD") == str(
        manifest.issue_base_commit(issue_index)
    )


def test_cycle_cap_stops_group_without_starting_later_task(tmp_path: Path) -> None:
    config, manifest, issue_index, issue_file, issue_text, repo = prepare_manifest(
        tmp_path, max_issue_cycles=1
    )
    task_one_workfile, task_two_workfile = plan_two_tasks(
        manifest, issue_index, issue_text
    )
    backend = PlannedGroupBackend(
        task_one_workfile=task_one_workfile,
        task_two_workfile=task_two_workfile,
        retry_task_one=True,
    )

    with pytest.raises(JeevesExit) as exc_info:
        run_group_iteration(
            config=config,
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=issue_text,
            backend=backend,
            lifecycle=IssueLifecycle(),
        )

    assert exc_info.value.details.classification == (
        "acceptance_state_incomplete_before_review"
    )
    assert backend.implementation_order == ["task-one"]
    assert git(repo, "rev-parse", "HEAD") == str(
        manifest.issue_base_commit(issue_index)
    )


def test_resume_continues_interrupted_later_task(tmp_path: Path) -> None:
    config, manifest, issue_index, issue_file, issue_text, repo = prepare_manifest(
        tmp_path
    )
    task_one_workfile, task_two_workfile = plan_two_tasks(
        manifest, issue_index, issue_text
    )
    first_backend = PlannedGroupBackend(
        task_one_workfile=task_one_workfile,
        task_two_workfile=task_two_workfile,
        interrupt_on_task_two_review_once=True,
    )

    with pytest.raises(InterruptedRunError):
        run_group_iteration(
            config=config,
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=issue_text,
            backend=first_backend,
            lifecycle=IssueLifecycle(),
        )

    second_backend = PlannedGroupBackend(
        task_one_workfile=task_one_workfile,
        task_two_workfile=task_two_workfile,
    )
    previous_cwd = Path.cwd()
    try:
        os.chdir(repo)
        with LogWriter(tmp_path / "resume.log") as log:
            resume_iteration(
                config, log, manifest.artifact_dir, second_backend, manifest
            )
    finally:
        os.chdir(previous_cwd)

    assert git(repo, "rev-list", "--count", "HEAD~2..HEAD") == "2"
