from __future__ import annotations

from pathlib import Path
from typing import Literal

from jeeves_core.core.budgets import BudgetDecision, accumulated_usage, evaluate_budgets
from jeeves_core.core.config import Config
from jeeves_core.core.errors import FailureDetails, die
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.stages import PipelineStage
from jeeves_core.execution.worktree import WorktreeExecution
from jeeves_core.issues.parsing import extract_issue_by_title, issue_heading_title
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def _workfile_is_inside_repository(issue_file: Path, repository_root: Path) -> bool:
    try:
        issue_file.resolve().relative_to(repository_root.resolve())
    except ValueError:
        return False
    return True


def resolve_issue_work_context(
    work_context: IssueWorkContext, execution: WorktreeExecution
) -> tuple[IssueWorkContext, Path | None]:
    editable_workfile = work_context.editable_workfile.resolve()
    source_issue_file = (
        None
        if work_context.source_issue_file is None
        else work_context.source_issue_file.resolve()
    )
    if not execution.enabled or not _workfile_is_inside_repository(
        editable_workfile, execution.repository_root
    ):
        return (
            IssueWorkContext(
                provider_type=work_context.provider_type,
                source_display_ref=work_context.source_display_ref,
                editable_workfile=editable_workfile,
                source_issue_file=source_issue_file,
                workfile_path=editable_workfile,
                provider_ref=work_context.provider_ref,
                source_display_label=work_context.source_display_label,
                selected_issue_text=work_context.selected_issue_text,
                editable_file=editable_workfile,
                source_ref=work_context.source_ref,
                original_source_ref=work_context.original_source_ref,
                execution_issue_text=work_context.execution_issue_text,
                mode=work_context.mode,
            ),
            source_issue_file,
        )
    return (
        IssueWorkContext(
            provider_type=work_context.provider_type,
            source_display_ref=work_context.source_display_ref,
            editable_workfile=execution.map_path(editable_workfile),
            source_issue_file=source_issue_file,
            workfile_path=execution.map_path(editable_workfile),
            provider_ref=work_context.provider_ref,
            source_display_label=work_context.source_display_label,
            selected_issue_text=work_context.selected_issue_text,
            editable_file=execution.map_path(editable_workfile),
            source_ref=work_context.source_ref,
            original_source_ref=work_context.original_source_ref,
            execution_issue_text=work_context.execution_issue_text,
            mode=work_context.mode,
        ),
        source_issue_file,
    )


def load_stage_issue_text(
    spec: PipelineStage,
    issue_work_context: IssueWorkContext,
    issue_heading: str,
) -> str:
    issue_text = extract_issue_by_title(
        issue_work_context.editable_workfile, issue_heading
    )
    if issue_text is None:
        whole_file_text = issue_work_context.editable_workfile.read_text(
            encoding="utf-8"
        )
        first_line = whole_file_text.splitlines()[0:1]
        if first_line and first_line[0] == issue_heading:
            return whole_file_text
    if issue_text is None:
        die(
            f"completed issue section disappeared before {spec.name}: {issue_heading}",
            classification="internal_error",
            issue_title=issue_heading_title(issue_heading),
            stage=spec.name,
        )
    return issue_text


def record_interrupted_stage_if_started(
    manifest: RunManifest, issue_index: int, stage_name: str
) -> None:
    try:
        manifest.record_stage_interrupted(
            issue_index,
            stage_name=stage_name,
            failure_message=f"interrupted during {stage_name}",
        )
    except KeyError:
        return


def record_issue_failure(
    manifest: RunManifest,
    issue_index: int,
    *,
    failure_category: str,
    failure_message: str,
    stage_name: str | None = None,
) -> None:
    manifest.record_issue_failure(
        issue_index,
        failure_category=failure_category,
        failure_message=failure_message,
        stage_name=stage_name,
    )


def failure_details(
    *,
    classification: str,
    message: str,
    issue_title: str,
    stage: str,
    artifact_paths: tuple[Path, ...],
) -> FailureDetails:
    return FailureDetails(
        classification=classification,
        message=message,
        issue_title=issue_title,
        stage=stage,
        artifact_paths=artifact_paths,
    )


def log_failure(log: LogWriter, details: FailureDetails) -> None:
    log.line(details.log_message())


def log_budget_decision(log: LogWriter, decision: BudgetDecision) -> None:
    observed = (
        f"{decision.observed:.6f}"
        if isinstance(decision.observed, float)
        else str(decision.observed)
    )
    limit = (
        f"{decision.limit:.6f}"
        if isinstance(decision.limit, float)
        else str(decision.limit)
    )
    log.line(
        "Budget check: "
        f"timing={decision.timing} stage={decision.stage_name} "
        f"scope={decision.scope} metric={decision.metric} "
        f"status={decision.status} observed={observed} limit={limit}"
    )


def enforce_budget_checks(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    observer: HarnessObserver,
    issue_index: int,
    issue_title: str,
    issue_file: Path,
    iteration_number: int,
    stage_name: str,
    timing: Literal["before_stage", "during_stage", "after_stage"],
    stage_usage: UsageTotals | None = None,
) -> None:
    decisions = evaluate_budgets(
        config.runtime.budgets,
        timing=timing,
        stage_name=stage_name,
        run_usage=accumulated_usage(manifest),
        stage_usage=stage_usage,
    )
    for decision in decisions:
        log_budget_decision(log, decision)
        manifest.record_budget_check(issue_index, decision)
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="budget_checked",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                iteration_number=iteration_number,
                issue_file=issue_file,
                issue_title=issue_title,
                stage_name=stage_name,
                status=decision.status,
                artifact_paths=(manifest.path, manifest.timeline_path),
                budget_timing=decision.timing,
                budget_scope=decision.scope,
                budget_metric=decision.metric,
                budget_observed=decision.observed,
                budget_limit=decision.limit,
            ),
        )
        if decision.status == "exceeded":
            die(
                decision.message,
                classification="budget_exceeded",
                issue_title=issue_title,
                stage=stage_name,
            )
