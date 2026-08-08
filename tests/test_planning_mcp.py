from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.reports import ReportValidationError
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.planning_mcp import ManifestPlanningStateService
from jeeves_core.execution.resume import infer_resume_target
from jeeves_core.execution.stages import (
    StageRunContext,
    pipeline_stages,
)
from jeeves_core.issues.acceptance import AcceptanceCriterionItem
from jeeves_core.persistence.run_manifest import RunManifest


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


def test_planning_keep_single_materializes_parent_task(tmp_path: Path) -> None:
    manifest, issue_index, issue_file, text = _manifest(tmp_path)
    service = ManifestPlanningStateService(manifest, issue_index, text)

    result = service.keep_single()

    group = manifest.issue_group_model(issue_index)
    assert result["title"] == "Plan me"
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
    assert (manifest.artifact_dir / Path(str(first["workfile"]))).exists()
    assert (manifest.artifact_dir / Path(str(second["workfile"]))).exists()
    assert group.atomic_tasks[0].acceptance_state[0]["text"] == "Group exists."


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
    group = manifest.issue_group_model(issue_index)
    assert [task.title for task in group.atomic_tasks] == ["Kept title"]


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
