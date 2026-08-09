from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from jeeves_core.core.budgets import accumulated_usage
from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER
from jeeves_core.core.reports import ReportValidationError, UsageTotals
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.contexts import (
    GitRuntimeContext,
    IssueExecutionContext,
    ObserverIssueContext,
    ObserverRuntimeContext,
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.iteration import run_selected_iteration
from jeeves_core.execution.planning_mcp import ManifestPlanningStateService
from jeeves_core.execution.prompts import build_planning_prompt
from jeeves_core.execution.quality_gates import InterruptedRunError
from jeeves_core.execution.resume import infer_resume_target, stage_index_by_name
from jeeves_core.execution.stages import (
    StageRecoveryContext,
    StageRunContext,
    pipeline_stages,
)
from jeeves_core.issues.acceptance import AcceptanceCriterionItem
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def _issue_text(title: str = "Plan me") -> str:
    return (
        f"# Issue 9: {title}\n"
        "\n"
        "- **Status**: Open\n"
        "- **Problem**: Work needs planning.\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First criterion.\n"
    )


def _manifest(tmp_path: Path) -> tuple[RunManifest, int, Path, str]:
    issue_file = tmp_path / "009-plan-me.md"
    text = _issue_text()
    issue_file.write_text(text, encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Plan me",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-9",
        selected_commit="abc123",
        acceptance_criteria_items=(
            AcceptanceCriterionItem("First criterion.", False),
        ),
    )
    return manifest, issue_index, issue_file, text


def _risky_issue_text() -> str:
    return "\n".join(
        [
            "# Issue 7: Cross-domain planning",
            "",
            "- **Status**: Open",
            "- **Problem**: Update provider, config, tests, and docs.",
            (
                "- **What to build**: Coordinate github provider behavior, "
                "config wiring, pytest coverage, and README updates."
            ),
            "- **Acceptance criteria**:",
            "  - [ ] Provider path works.",
            "  - [ ] Config path works.",
            "  - [ ] Test path works.",
            "  - [ ] Doc path works.",
            "  - [ ] Another provider slice works.",
            "  - [ ] Another config slice works.",
            "  - [ ] Another test slice works.",
            "  - [ ] Another doc slice works.",
        ]
    )


def _cohesive_but_risky_issue_text() -> str:
    return "\n".join(
        [
            "# Issue 8: Cohesive planning",
            "",
            "- **Status**: Open",
            "- **Problem**: Keep one small cohesive config change together.",
            "- **Acceptance criteria**:",
            "  - [ ] Update one config path.",
            "  - [ ] Update one helper call.",
            "  - [ ] Update one test expectation.",
            "  - [ ] Update one doc note.",
            "  - [ ] Update one manifest field.",
        ]
    )


def _planning_stage_context(
    *,
    manifest: RunManifest,
    issue_index: int,
    issue_file: Path,
    issue_text: str,
    issue_title: str,
    issue_heading: str,
    branch: str,
) -> StageRunContext:
    def invoke_git_reader(
        reader: Callable[..., str | Path], cwd: Path | None = None
    ) -> str | Path:
        return reader(cwd)

    return StageRunContext(
        config=Config(
            issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
            runtime=RuntimeConfig(iterations=1),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        ),
        issue_work_context=local_issue_work_context(issue_file),
        issue_title=issue_title,
        issue_heading=issue_heading,
        issue_file=issue_file,
        issue_text=issue_text,
        manifest=manifest,
        issue_index=issue_index,
        resolve_commit=lambda _candidate: None,
        current_git_branch=lambda *_args: branch,
        current_git_commit=lambda *_args: "abc123",
        invoke_git_reader=invoke_git_reader,
        pre_stage_branch=branch,
        pre_stage_commit="abc123",
        post_stage_branch=branch,
        post_stage_commit="abc123",
    )


class PlanningCapableBackend:
    def __init__(self) -> None:
        self.requests: list[AgentRequest] = []
        self.planning_mcp_urls: list[str | None] = []

    def set_planning_mcp_url(self, planning_mcp_url: str | None) -> None:
        self.planning_mcp_urls.append(planning_mcp_url)

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if request.report_prefixes == ("Implemented issue",):
            return AgentResult(
                returncode=0,
                report=(
                    "Implemented issue: Plan me\n"
                    "Branch: issue-9\n"
                    "Changed files: docs/example.md\n"
                    "Quality gates: not run\n"
                    "Assumptions: none\n"
                    "Follow-up: none"
                ),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )
        if request.report_prefixes == ("Reviewed issue",):
            raise KeyboardInterrupt
        raise AssertionError(f"unexpected request: {request}")


class AtomicTaskBackend:
    def __init__(self, task_workfile: Path) -> None:
        self.task_workfile = task_workfile
        self.requests: list[AgentRequest] = []
        self.planning_mcp_urls: list[str | None] = []

    def set_planning_mcp_url(self, planning_mcp_url: str | None) -> None:
        self.planning_mcp_urls.append(planning_mcp_url)

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if request.report_prefixes == ("Implemented issue",):
            self.task_workfile.write_text(
                "# Atomic task\n\nImplement atomic task.\n\n"
                "- **Acceptance criteria**:\n"
                "  - [x] Atomic task complete.\n",
                encoding="utf-8",
            )
            return AgentResult(
                returncode=0,
                report=(
                    "Implemented issue: Atomic task\n"
                    "Branch: issue-9\n"
                    "Changed files: docs/example.md\n"
                    "Quality gates: none\n"
                    "Assumptions: none\n"
                    "Follow-up: none"
                ),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )
        if request.report_prefixes == ("Reviewed issue",):
            raise KeyboardInterrupt
        raise AssertionError(f"unexpected request: {request}")


def _git_runtime(tmp_path: Path) -> GitRuntimeContext:
    def read_current_context(_cwd: Path | None = None) -> tuple[str, str]:
        return "issue-9", "abc123"

    def resolve_repository_commit(_root: Path, candidate: str) -> str:
        return candidate

    def invoke_reader(
        reader: Callable[..., str | Path], cwd: Path | None = None
    ) -> str | Path:
        return reader(cwd)

    return GitRuntimeContext(
        read_current_context=read_current_context,
        resolve_repository_commit=resolve_repository_commit,
        current_branch=lambda *_args: "issue-9",
        current_commit=lambda *_args: "abc123",
        current_repository_root=lambda *_args: tmp_path,
        invoke_reader=invoke_reader,
    )


def test_planning_keep_single_materializes_parent_task(tmp_path: Path) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    result = service.keep_single()

    group = manifest.issue_group_model(issue_index)
    assert result["title"] == "Plan me"
    assert result["body"] == text
    assert len(group.atomic_tasks) == 1
    assert group.atomic_tasks[0].issue_file == Path(str(issue_file))
    assert manifest.issue_acceptance_records(issue_index)[0].text == "First criterion."


def test_planning_registers_multiple_materialized_tasks(tmp_path: Path) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    first = service.register_task(
        title="Add manifest model",
        body="Persist task group.",
        rationale="Needed first.",
        acceptance_criteria=["Group exists."],
        order=1,
    )
    second = service.register_task(
        title="Wire planning stage",
        body="Run planner before implementation.",
        rationale="Depends on model.",
        acceptance_criteria=["Stage uses planning model."],
        order=2,
    )

    listed = service.list()
    group = manifest.issue_group_model(issue_index)
    assert [task.title for task in group.atomic_tasks] == [
        "Add manifest model",
        "Wire planning stage",
    ]
    assert len(cast(list[object], listed["tasks"])) == 2
    assert first["body"] == "Persist task group."
    assert second["body"] == "Run planner before implementation."
    assert (manifest.artifact_dir / Path(str(first["workfile"]))).exists()
    assert (manifest.artifact_dir / Path(str(second["workfile"]))).exists()
    assert group.atomic_tasks[0].acceptance_state[0]["text"] == "Group exists."


def test_planning_register_task_ignores_parent_issue_workfile_path(
    tmp_path: Path,
) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    registered = service.register_task(
        title="Safe split task",
        body="Implement safe split task.",
        rationale="Should not dirty parent issue file.",
        acceptance_criteria=["Safe split complete."],
        order=1,
        workfile_path=str(issue_file),
    )

    workfile = Path(str(registered["workfile"]))
    assert workfile.parts[:1] == ("issue-workfiles",)
    assert (manifest.artifact_dir / workfile).exists()
    assert issue_file.read_text(encoding="utf-8") == text


def test_planning_register_task_preserves_split_workfile_path_and_acceptance_criteria(
    tmp_path: Path,
) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    registered = service.register_task(
        title="Add manifest model",
        body="Persist task group.",
        rationale="Needed first.",
        acceptance_criteria=["Group exists.", "Group is persisted."],
        order=1,
        workfile_path="issue-workfiles/plan-me/001-add-manifest-model.md",
    )

    workfile = Path(str(registered["workfile"]))
    group = manifest.issue_group_model(issue_index)

    assert workfile == Path("issue-workfiles/plan-me/001-add-manifest-model.md")
    assert (manifest.artifact_dir / workfile).exists()
    assert registered["acceptance"] == [
        {"text": "Group exists.", "checked": False},
        {"text": "Group is persisted.", "checked": False},
    ]
    assert group.atomic_tasks[0].body_workfile_path == workfile
    assert [item["text"] for item in group.atomic_tasks[0].acceptance_state] == [
        "Group exists.",
        "Group is persisted.",
    ]
    assert [item["origin"] for item in group.atomic_tasks[0].acceptance_state] == [
        "model_update",
        "model_update",
    ]
    rendered_workfile = (manifest.artifact_dir / workfile).read_text(encoding="utf-8")
    assert "Group exists." in rendered_workfile
    assert "Group is persisted." in rendered_workfile


def test_parent_planning_stage_survives_task_split_before_finish(
    tmp_path: Path,
) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    prompt = tmp_path / "iteration-001-planning.prompt.md"
    output = tmp_path / "iteration-001-planning.output"
    manifest.record_issue_state(issue_index, "planning_running", stage_name="planning")
    manifest.record_stage_start(
        issue_index,
        stage_name="planning",
        prompt_snapshot=prompt,
        raw_output=output,
    )
    service = ManifestPlanningStateService(manifest, issue_index, text)

    service.register_task(
        title="First atomic task",
        body="Implement first part.",
        rationale="Runs first.",
        acceptance_criteria=["First part complete."],
        order=1,
    )
    service.register_task(
        title="Second atomic task",
        body="Implement second part.",
        rationale="Runs second.",
        acceptance_criteria=["Second part complete."],
        order=2,
    )
    planning_report = "Planned issue: Plan me\nTasks: 2\nDecision: split"

    manifest.record_stage_backend_result(
        issue_index,
        stage_name="planning",
        returncode=0,
        final_report_text=planning_report,
        usage=UsageTotals(total_tokens=7),
        elapsed_seconds=0.1,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="planning",
        status="completed",
        returncode=0,
        final_report_text=planning_report,
        parsed_report={"report": planning_report, "tasks": "2", "decision": "split"},
        usage=UsageTotals(total_tokens=7),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "planning_done", stage_name="planning")

    issue_entry = manifest.selected_issues[issue_index]
    group_entry = cast(dict[str, object], issue_entry["issue_group"])
    parent_stages = cast(list[dict[str, object]], group_entry["parent_stages"])
    atomic_tasks = cast(list[dict[str, object]], group_entry["atomic_tasks"])

    assert parent_stages[0]["stage_name"] == "planning"
    assert parent_stages[0]["status"] == "completed"
    assert parent_stages[0]["token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 7,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
    }
    assert [task["stages"] for task in atomic_tasks] == [[], []]
    assert manifest.latest_stage_entry_for_cycle(issue_index, "planning", 1) is (
        parent_stages[0]
    )
    assert accumulated_usage(manifest).total_tokens == 7


def test_resume_after_split_parent_planning_starts_implementation(
    tmp_path: Path,
) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    prompt = tmp_path / "iteration-001-planning.prompt.md"
    output = tmp_path / "iteration-001-planning.output"
    planning_report = "Planned issue: Plan me\nTasks: 1\nDecision: split"
    manifest.record_stage_start(
        issue_index,
        stage_name="planning",
        prompt_snapshot=prompt,
        raw_output=output,
    )
    ManifestPlanningStateService(manifest, issue_index, text).register_task(
        title="Atomic task",
        body="Implement atomic task.",
        rationale="Ready for implementation.",
        acceptance_criteria=["Atomic task complete."],
        order=1,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="planning",
        status="completed",
        returncode=0,
        final_report_text=planning_report,
        parsed_report={"report": planning_report, "tasks": "1", "decision": "split"},
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "planning_done", stage_name="planning")

    resume_state, start_stage_index, _action, _target_cycle = infer_resume_target(
        manifest,
        issue_index,
        manifest.selected_issues[issue_index],
    )

    assert resume_state == "planning_done"
    assert (
        pipeline_stages(include_planning=True)[start_stage_index].name
        == "implementation"
    )


def test_atomic_task_iteration_does_not_run_planning_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.iteration.pipeline_stages", pipeline_stages
    )
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    manifest.selected_issues[issue_index]["git_safety_enforced"] = False
    planned_task = ManifestPlanningStateService(
        manifest, issue_index, text
    ).register_task(
        title="Atomic task",
        body="Implement atomic task.",
        rationale="Already materialized by parent planning.",
        acceptance_criteria=["Atomic task complete."],
        order=1,
    )
    task_workfile = manifest.artifact_dir / Path(str(planned_task["workfile"]))
    backend = AtomicTaskBackend(task_workfile)
    work_context = local_issue_work_context(issue_file)

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError):
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=Config(
                            issue_source=IssueSourceConfig(
                                issues_file=issue_file,
                                issues_dir=None,
                            ),
                            runtime=RuntimeConfig(iterations=1),
                            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
                        ),
                        log=log,
                        tmp_dir=tmp_path,
                        backend=backend,
                        issue=IssueExecutionContext(
                            iteration_number=1,
                            manifest=manifest,
                            issue_index=issue_index,
                            issue=ObserverIssueContext(
                                issue_file=issue_file,
                                issue_work_context=work_context,
                                issue_title="Plan me",
                                issue_heading="# Issue 9: Plan me",
                                original_issue_file=issue_file,
                                execution_issue_file=issue_file,
                            ),
                        ),
                        git=_git_runtime(tmp_path),
                        runtime=ObserverRuntimeContext(
                            observer=NO_OP_HARNESS_OBSERVER,
                            emit_failure_event=lambda *_args, **_kwargs: None,
                            emit_interruption_event=lambda *_args, **_kwargs: None,
                        ),
                    ),
                    issue_text=text,
                    start_stage_index=0,
                    state_before_resume=None,
                    issue_lifecycle=IssueLifecycle(),
                    post_review_action=None,
                    post_review_target_cycle=None,
                    provider_request_error_message=lambda *_args: "provider error",
                    stage_index_by_name=stage_index_by_name,
                )
            )

    assert backend.requests
    assert all(
        request.report_prefixes != ("Planned issue",) for request in backend.requests
    )


def test_planning_resume_lists_updates_and_drops_existing_tasks(tmp_path: Path) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)
    first = service.register_task(
        title="Old title",
        body="Old body.",
        rationale="Old rationale.",
        acceptance_criteria=["Old criterion."],
        order=1,
    )
    service.register_task(
        title="Kept title",
        body="Kept body.",
        rationale="Kept rationale.",
        acceptance_criteria=["Kept criterion."],
        order=2,
    )

    task_id = str(first["id"])
    assert service.list()["tasks"]
    service.update_task(
        task_id=task_id,
        title="New title",
        acceptance_criteria=["New criterion."],
    )
    service.drop_task(task_id=task_id)

    tasks = cast(list[dict[str, object]], service.list()["tasks"])
    assert [task["title"] for task in tasks] == ["Kept title"]
    assert tasks[0]["body"] == "Kept body."
    group = manifest.issue_group_model(issue_index)
    assert [task.title for task in group.atomic_tasks] == ["Kept title"]


def test_planning_register_task_replaces_stale_single_task_on_split(
    tmp_path: Path,
) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    service.keep_single(rationale="Already atomic.")
    registered = service.register_task(
        title="First atomic task",
        body="Implement first part.",
        rationale="Split out first part.",
        acceptance_criteria=["First part complete."],
        order=1,
    )

    tasks = cast(list[dict[str, object]], service.list()["tasks"])
    group = manifest.issue_group_model(issue_index)

    assert [task["title"] for task in tasks] == ["First atomic task"]
    assert tasks[0]["workfile"] == registered["workfile"]
    assert tasks[0]["issue_file"] == registered["issue_file"]
    assert tasks[0]["acceptance"] == [
        {"text": "First part complete.", "checked": False}
    ]
    assert Path(str(registered["workfile"])).name.startswith("001-")
    assert Path(str(registered["workfile"])) != issue_file
    assert [task.title for task in group.atomic_tasks] == ["First atomic task"]
    assert group.atomic_tasks[0].body_workfile_path == Path(str(registered["workfile"]))


def test_planning_drop_task_refuses_last_task(tmp_path: Path) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)
    registered = service.register_task(
        title="Only title",
        body="Only body.",
        rationale="Only rationale.",
        acceptance_criteria=["Only criterion."],
        order=1,
    )

    with pytest.raises(ValueError, match="cannot drop the last planned task"):
        service.drop_task(task_id=str(registered["id"]))

    assert len(manifest.issue_group_model(issue_index).atomic_tasks) == 1


def test_run_manifest_recovers_empty_legacy_task_group(tmp_path: Path) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)
    registered = service.keep_single()
    issue_group = cast(
        dict[str, object], manifest.selected_issues[issue_index]["issue_group"]
    )
    issue_group["atomic_tasks"] = []
    manifest.record_completed_iterations(0)

    loaded = RunManifest.load(manifest.path)
    group = loaded.issue_group_model(issue_index)

    assert [task.atomic_task_id for task in group.atomic_tasks] == [
        str(registered["id"])
    ]


def test_planning_stage_refuses_empty_plan(tmp_path: Path) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)
    service.keep_single()
    stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )

    def invoke_git_reader(
        reader: Callable[..., str | Path], cwd: Path | None = None
    ) -> str | Path:
        return reader(cwd)

    with pytest.raises(ReportValidationError):
        stage.runner.evaluate_report(
            "Planned issue: Plan me\nTasks: 0\nDecision: split",
            StageRunContext(
                config=Config(
                    issue_source=IssueSourceConfig(
                        issues_file=issue_file,
                        issues_dir=None,
                    ),
                    runtime=RuntimeConfig(),
                    opencode=OpenCodeConfig(model="openai/gpt-5.4"),
                ),
                issue_work_context=local_issue_work_context(issue_file),
                issue_title="Plan me",
                issue_heading="# Issue 9: Plan me",
                issue_file=issue_file,
                issue_text=text,
                manifest=manifest,
                issue_index=issue_index,
                resolve_commit=lambda _candidate: None,
                current_git_branch=lambda *_args: "issue-9",
                current_git_commit=lambda *_args: "abc123",
                invoke_git_reader=invoke_git_reader,
                pre_stage_branch="issue-9",
                pre_stage_commit="abc123",
                post_stage_branch="issue-9",
                post_stage_commit="abc123",
            ),
        )


def test_planning_prompt_includes_existing_task_recovery_context(
    tmp_path: Path,
) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)
    service.register_task(
        title="Kept title",
        body="Kept body.",
        rationale="Kept rationale.",
        acceptance_criteria=["Kept criterion."],
        order=1,
    )

    prompt = build_planning_prompt(
        local_issue_work_context(issue_file),
        text,
        existing_tasks=service.list(),
    )

    assert "planning_keep_single" in prompt
    assert "Do not over-split" in prompt
    assert "Kept title" in prompt
    assert "Kept body." in prompt
    assert "Kept rationale." in prompt


def test_planning_prompt_marks_small_issue_low_risk(tmp_path: Path) -> None:
    prompt = build_planning_prompt(
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Tiny task\n\n- **Acceptance criteria**:\n  - [ ] One thing.\n",
        existing_tasks={"planned": False, "tasks": []},
    )

    assert "Planning risk signal:" in prompt
    assert "level: low" in prompt
    assert "matched signals: none" in prompt
    assert "prior token diagnostics: none" in prompt


def test_planning_prompt_marks_large_multi_domain_issue_high_risk(
    tmp_path: Path,
) -> None:
    prompt = build_planning_prompt(
        local_issue_work_context(tmp_path / "issues.md"),
        "\n".join(
            [
                "# Issue 7: Cross-domain planning",
                "",
                "- **Problem**: Update provider, config, tests, and docs.",
                (
                    "- **What to build**: Coordinate github provider behavior, "
                    "config wiring, pytest coverage, and README updates."
                ),
                "- **Acceptance criteria**:",
                "  - [ ] Provider path works.",
                "  - [ ] Config path works.",
                "  - [ ] Test path works.",
                "  - [ ] Doc path works.",
                "  - [ ] Another provider slice works.",
                "  - [ ] Another config slice works.",
                "  - [ ] Another test slice works.",
                "  - [ ] Another doc slice works.",
            ]
        ),
        existing_tasks={"planned": False, "tasks": []},
        recovery_context=StageRecoveryContext(
            stage_name="planning",
            prior_status="failed",
            prior_attempt_number=2,
            artifact_paths=(),
            base_git_branch="main",
            base_git_commit="abc123",
            current_git_branch="issue-7",
            current_git_commit="def456",
            token_usage={
                "input_tokens": 120,
                "output_tokens": 80,
                "reasoning_tokens": 30,
                "total_tokens": 230,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
            },
            largest_tool_output_source="read",
        ),
    )

    assert "level: high" in prompt
    assert "matched signals: provider, config, test, doc" in prompt
    assert "tokens total=230 input=120 output=80 reasoning=30" in prompt
    assert "largest_tool_output=read" in prompt
    assert "Elevated or high risk should default to ordered atomic splits." in prompt
    assert (
        "Only use `planning_keep_single` for risky issues when the rationale names "
        "a concrete low-risk signal and explains why a split would be wasteful."
        in prompt
    )
    assert (
        "If a risky issue stays single without that rationale, stop planning with a "
        "compact diagnostic instead of starting implementation." in prompt
    )


def test_high_risk_multi_surface_issue_accepts_split_plan(tmp_path: Path) -> None:
    risky_text = _risky_issue_text()
    issue_file = tmp_path / "007-cross-domain-planning.md"
    issue_file.write_text(risky_text, encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Cross-domain planning",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-7",
        selected_commit="abc123",
    )
    service = ManifestPlanningStateService(manifest, issue_index, risky_text)
    service.register_task(
        title="Split provider and config work",
        body="Update provider and config wiring.",
        rationale="Break cross-domain work into ordered slices.",
        acceptance_criteria=["Provider path works.", "Config path works."],
        order=1,
    )
    service.register_task(
        title="Split test and docs work",
        body="Update tests and docs.",
        rationale="Keep remaining slices separate.",
        acceptance_criteria=["Test path works.", "Doc path works."],
        order=2,
    )

    planning_stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )
    result = planning_stage.runner.evaluate_report(
        "Planned issue: Cross-domain planning\nTasks: 2\nDecision: split",
        _planning_stage_context(
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=risky_text,
            issue_title="Cross-domain planning",
            issue_heading="# Issue 7: Cross-domain planning",
            branch="issue-7",
        ),
    )

    group = manifest.issue_group_model(issue_index)
    assert cast(dict[str, object], result.parsed_report)["decision"] == "split"
    assert len(group.atomic_tasks) == 2


def test_risky_keep_single_without_low_risk_rationale_is_rejected(
    tmp_path: Path,
) -> None:
    risky_text = _risky_issue_text()
    issue_file = tmp_path / "007-cross-domain-planning.md"
    issue_file.write_text(risky_text, encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Cross-domain planning",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-7",
        selected_commit="abc123",
    )
    ManifestPlanningStateService(manifest, issue_index, risky_text).keep_single()

    planning_stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )

    with pytest.raises(
        ReportValidationError,
        match="split or concrete low-risk keep_single rationale",
    ):
        planning_stage.runner.evaluate_report(
            "Planned issue: Cross-domain planning\nTasks: 1\nDecision: single",
            _planning_stage_context(
                manifest=manifest,
                issue_index=issue_index,
                issue_file=issue_file,
                issue_text=risky_text,
                issue_title="Cross-domain planning",
                issue_heading="# Issue 7: Cross-domain planning",
                branch="issue-7",
            ),
        )


def test_small_issue_keep_single_remains_allowed(tmp_path: Path) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    ManifestPlanningStateService(manifest, issue_index, text).keep_single(
        rationale="Already atomic."
    )
    planning_stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )

    result = planning_stage.runner.evaluate_report(
        "Planned issue: Plan me\nTasks: 1\nDecision: single",
        _planning_stage_context(
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=text,
            issue_title="Plan me",
            issue_heading="# Issue 9: Plan me",
            branch="issue-9",
        ),
    )

    assert cast(dict[str, object], result.parsed_report)["decision"] == "single"


def test_elevated_risky_keep_single_with_concrete_rationale_is_allowed(
    tmp_path: Path,
) -> None:
    issue_text = _cohesive_but_risky_issue_text()
    issue_file = tmp_path / "008-cohesive-planning.md"
    issue_file.write_text(issue_text, encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Cohesive planning",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-8",
        selected_commit="abc123",
    )
    ManifestPlanningStateService(manifest, issue_index, issue_text).keep_single(
        rationale="Already a small cohesive one file slice with one concern."
    )

    planning_stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )

    result = planning_stage.runner.evaluate_report(
        "Planned issue: Cohesive planning\nTasks: 1\nDecision: single",
        _planning_stage_context(
            manifest=manifest,
            issue_index=issue_index,
            issue_file=issue_file,
            issue_text=issue_text,
            issue_title="Cohesive planning",
            issue_heading="# Issue 8: Cohesive planning",
            branch="issue-8",
        ),
    )

    assert cast(dict[str, object], result.parsed_report)["decision"] == "single"


def test_planning_resume_re_registers_equivalent_task_without_duplication(
    tmp_path: Path,
) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    first = service.register_task(
        title="Wire planning stage",
        body="Run planner before implementation.",
        rationale="Resume existing task.",
        acceptance_criteria=["Stage uses planning model."],
        order=1,
    )
    second = service.register_task(
        title="Wire planning stage",
        body="Run planner before implementation.",
        rationale="Resume existing task with same shape.",
        acceptance_criteria=["Stage uses planning model."],
        order=1,
    )

    tasks = cast(list[dict[str, object]], service.list()["tasks"])

    assert len(tasks) == 1
    assert tasks[0]["id"] == second["id"]
    assert tasks[0]["title"] == "Wire planning stage"
    assert tasks[0]["rationale"] == "Resume existing task with same shape."
    assert first["workfile"] == second["workfile"]


def test_retry_attempt_risky_keep_single_uses_recovery_diagnostics(
    tmp_path: Path,
) -> None:
    issue_text = "\n".join(
        [
            "# Issue 9: Retry me",
            "",
            "- **Status**: Open",
            "- **Problem**: Keep work small.",
            "- **Acceptance criteria**:",
            "  - [ ] First criterion.",
            "  - [ ] Second criterion.",
            "  - [ ] Third criterion.",
        ]
    )
    issue_file = tmp_path / "009-retry-me.md"
    issue_file.write_text(issue_text, encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Retry me",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-9",
        selected_commit="abc123",
    )
    ManifestPlanningStateService(manifest, issue_index, issue_text).keep_single(
        rationale="Already atomic."
    )

    planning_stage = next(
        stage
        for stage in pipeline_stages(include_planning=True)
        if stage.name == "planning"
    )
    planning_context = _planning_stage_context(
        manifest=manifest,
        issue_index=issue_index,
        issue_file=issue_file,
        issue_text=issue_text,
        issue_title="Retry me",
        issue_heading="# Issue 9: Retry me",
        branch="issue-9",
    )
    planning_context = replace(
        planning_context,
        recovery_context=StageRecoveryContext(
            stage_name="planning",
            prior_status="failed",
            prior_attempt_number=2,
            artifact_paths=(),
            base_git_branch="main",
            base_git_commit="abc123",
            current_git_branch="issue-9",
            current_git_commit="def456",
            token_usage={
                "input_tokens": 120,
                "output_tokens": 80,
                "reasoning_tokens": 30,
                "total_tokens": 230,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
            },
            largest_tool_output_source="read",
        ),
    )

    with pytest.raises(
        ReportValidationError,
        match="split or concrete low-risk keep_single rationale",
    ):
        planning_stage.runner.evaluate_report(
            "Planned issue: Retry me\nTasks: 1\nDecision: single",
            planning_context,
        )


def test_resume_after_planning_restarts_interrupted_implementation(
    tmp_path: Path,
) -> None:
    manifest, issue_index, _issue_file, text = _manifest(tmp_path)
    ManifestPlanningStateService(manifest, issue_index, text).keep_single()
    planning_report = "Planned issue: Plan me\nTasks: 1\nDecision: single"
    planning_prompt = tmp_path / "iteration-001-planning.prompt.md"
    planning_output = tmp_path / "iteration-001-planning.output"
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"

    manifest.record_stage_start(
        issue_index,
        stage_name="planning",
        prompt_snapshot=planning_prompt,
        raw_output=planning_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="planning",
        status="completed",
        returncode=0,
        final_report_text=planning_report,
        parsed_report={"report": planning_report},
        usage=None,
        elapsed_seconds=0.1,
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )

    resume_state, start_stage_index, _action, _target_cycle = infer_resume_target(
        manifest,
        issue_index,
        manifest.selected_issues[issue_index],
    )

    assert resume_state == "planning_done"
    assert (
        pipeline_stages(include_planning=True)[start_stage_index].name
        == "implementation"
    )


def test_resume_after_planning_executes_implementation_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.iteration.pipeline_stages", pipeline_stages
    )
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    manifest.selected_issues[issue_index]["git_safety_enforced"] = False
    ManifestPlanningStateService(manifest, issue_index, text).keep_single()
    planning_report = "Planned issue: Plan me\nTasks: 1\nDecision: single"
    planning_prompt = tmp_path / "iteration-001-planning.prompt.md"
    planning_output = tmp_path / "iteration-001-planning.output"
    manifest.record_stage_start(
        issue_index,
        stage_name="planning",
        prompt_snapshot=planning_prompt,
        raw_output=planning_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="planning",
        status="completed",
        returncode=0,
        final_report_text=planning_report,
        parsed_report={"report": planning_report},
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "planning_done")
    resume_state, start_stage_index, post_review_action, target_cycle = (
        infer_resume_target(
            manifest,
            issue_index,
            manifest.selected_issues[issue_index],
        )
    )
    backend = PlanningCapableBackend()
    work_context = local_issue_work_context(issue_file)
    issue_file.write_text(
        text.replace("- [ ] First criterion.", "- [x] First criterion."),
        encoding="utf-8",
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=Config(
                            issue_source=IssueSourceConfig(
                                issues_file=issue_file,
                                issues_dir=None,
                            ),
                            runtime=RuntimeConfig(iterations=1),
                            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
                        ),
                        log=log,
                        tmp_dir=tmp_path,
                        backend=backend,
                        issue=IssueExecutionContext(
                            iteration_number=1,
                            manifest=manifest,
                            issue_index=issue_index,
                            issue=ObserverIssueContext(
                                issue_file=issue_file,
                                issue_work_context=work_context,
                                issue_title="Plan me",
                                issue_heading="# Issue 9: Plan me",
                                original_issue_file=issue_file,
                                execution_issue_file=issue_file,
                            ),
                        ),
                        git=_git_runtime(tmp_path),
                        runtime=ObserverRuntimeContext(
                            observer=NO_OP_HARNESS_OBSERVER,
                            emit_failure_event=lambda *_args, **_kwargs: None,
                            emit_interruption_event=lambda *_args, **_kwargs: None,
                        ),
                    ),
                    issue_text=text,
                    start_stage_index=start_stage_index,
                    state_before_resume=resume_state,
                    issue_lifecycle=IssueLifecycle(),
                    post_review_action=post_review_action,
                    post_review_target_cycle=target_cycle,
                    provider_request_error_message=lambda *_args: "provider error",
                    stage_index_by_name=stage_index_by_name,
                )
            )

    assert excinfo.value.stage == "review"
    requests = [
        (request.report_prefixes, request.output_file.name)
        for request in backend.requests
    ]
    assert requests == [
        (("Implemented issue",), "iteration-001-implement.output"),
        (("Reviewed issue",), "iteration-001-review.output"),
    ]
