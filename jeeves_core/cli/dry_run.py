from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from jeeves_core.core.config import Config
from jeeves_core.execution.loop import ResumeValidationError
from jeeves_core.issues.locks import ActionableIssueLocksError, IssueLockOwner


@dataclass(frozen=True)
class DryRunStagePlan:
    name: str
    prompt_snapshot: Path | None
    raw_output: Path | None
    run_command: list[str]


@dataclass(frozen=True)
class DryRunPlan:
    issue_file: Path
    issue_title: str
    issue_source_ref: str
    provider_description: str
    workfile_path: Path
    stages: tuple[DryRunStagePlan, ...]
    server_command: list[str]
    iteration_number: int
    resume_stage: str | None = None


def shlex_join(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def build_dry_run_plan(
    config: Config,
    *,
    cwd: Path,
    load_resume_manifest: Callable,
    validate_resume_plan: Callable,
    find_next_issue_for_planning: Callable,
    issue_lock_manager: Callable,
    worktree_issue_actionable_filter: Callable,
    git_repository_root: Callable,
    issue_source_description: Callable,
    pipeline_stages: Callable,
    build_stage_artifact_path: Callable,
    build_opencode_command: Callable,
    build_opencode_server_command: Callable,
    issue_heading_title: Callable,
    build_local_issue_work_context: Callable,
    die: Callable,
) -> DryRunPlan | None:
    iteration_number = 1
    planned_pipeline_stages = pipeline_stages()
    resume_stage = None
    if config.runtime.resume_manifest is not None:
        manifest = load_resume_manifest(config.runtime.resume_manifest)
        try:
            resume_plan = validate_resume_plan(config, manifest, sync_issue_file=False)
        except ResumeValidationError as error:
            die(error.detail, classification=error.classification)
        issue_file = resume_plan.issue_file
        issue_title = resume_plan.issue_title
        issue_source_ref = resume_plan.issue_work_context.source_display_ref
        workfile_path = resume_plan.issue_work_context.workfile_path
        iteration_number = resume_plan.iteration_number
        planned_pipeline_stages = planned_pipeline_stages[
            resume_plan.start_stage_index :
        ]
        resume_stage = pipeline_stages()[resume_plan.start_stage_index].name
    else:
        repository_root = git_repository_root(cwd)
        try:
            issue = find_next_issue_for_planning(
                config.issue_source,
                lock_manager=issue_lock_manager(repository_root),
                owner=IssueLockOwner.for_run(
                    run_id="dry-run",
                    artifact_path=cwd / "run-manifest.json",
                ),
                include_issue=worktree_issue_actionable_filter(
                    config=config,
                    repository_root=repository_root,
                ),
            )
        except ActionableIssueLocksError as error:
            die(
                error.conflicts[0].reason,
                classification="issue_locked",
                artifact_paths=(error.conflicts[0].lock_path,),
            )
        if issue is None:
            return None
        issue_work_context = issue.work_context or build_local_issue_work_context(
            issue.issue_file,
            issue.text,
        )
        issue_file = issue_work_context.workfile_path
        issue_source_ref = issue_work_context.source_display_ref
        workfile_path = issue_work_context.workfile_path
        selected_issue_text = issue_work_context.selected_issue_text or issue.text
        _issue_heading, issue_title = issue_heading_title(selected_issue_text)

    artifact_dir = config.runtime.dry_run_artifact_dir
    stages: list[DryRunStagePlan] = []
    for spec in planned_pipeline_stages:
        prompt_snapshot = None
        raw_output = None
        if artifact_dir is not None:
            prompt_snapshot = build_stage_artifact_path(
                artifact_dir,
                iteration_number,
                spec.artifact_slug,
                "prompt.md",
            )
            raw_output = build_stage_artifact_path(
                artifact_dir,
                iteration_number,
                spec.artifact_slug,
                "output",
            )
        stages.append(
            DryRunStagePlan(
                name=spec.name,
                prompt_snapshot=prompt_snapshot,
                raw_output=raw_output,
                run_command=build_opencode_command(
                    "<opencode-server-url>",
                    config.opencode.model,
                    f"<{spec.name} prompt>",
                    cwd=cwd,
                ),
            )
        )

    return DryRunPlan(
        issue_file=issue_file,
        issue_title=issue_title,
        issue_source_ref=issue_source_ref,
        provider_description=issue_source_description(config.issue_source),
        workfile_path=workfile_path,
        stages=tuple(stages),
        server_command=build_opencode_server_command(),
        iteration_number=iteration_number,
        resume_stage=resume_stage,
    )


def print_dry_run_plan(
    config: Config,
    *,
    build_dry_run_plan: Callable[[Config], DryRunPlan | None],
    issue_source_description: Callable,
    format_path: Callable[[Path], str],
) -> None:
    plan = build_dry_run_plan(config)
    if plan is None:
        print(
            "jeeves: no actionable issue currently available in "
            f"{issue_source_description(config.issue_source)}"
        )
        return
    print("Dry run: valid plan")
    print(f"Issue source: {plan.provider_description}")
    print(f"Issue source ref: {plan.issue_source_ref}")
    print(f"Issue title: {plan.issue_title}")
    print(f"Workfile: {format_path(plan.workfile_path)}")
    if plan.resume_stage is not None:
        print(f"Resume iteration: {plan.iteration_number}")
        print(f"Resume stage: {plan.resume_stage}")
    print("Stages: " + ", ".join(stage.name for stage in plan.stages))
    if config.runtime.dry_run_artifact_dir is None:
        print("Artifact destinations: unavailable unless --dry-run-artifact-dir is set")
    else:
        print(f"Artifact dir: {format_path(config.runtime.dry_run_artifact_dir)}")
        for stage in plan.stages:
            assert stage.prompt_snapshot is not None
            assert stage.raw_output is not None
            print(f"{stage.name} prompt snapshot: {format_path(stage.prompt_snapshot)}")
            print(f"{stage.name} raw output: {format_path(stage.raw_output)}")
    print("Backend server command: " + shlex_join(plan.server_command))
    for stage in plan.stages:
        print(f"Backend {stage.name} command: {shlex_join(stage.run_command)}")
