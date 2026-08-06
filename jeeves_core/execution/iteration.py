from __future__ import annotations

from pathlib import Path
from typing import Callable, Literal, cast

from jeeves_core.core.budgets import BudgetDecision, accumulated_usage, evaluate_budgets
from jeeves_core.core.config import Config
from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import (
    ReportParseError,
    ReportValidationError,
    UsageTotals,
    format_report,
)
from jeeves_core.core.terminal import BOLD, MUTED, style
from jeeves_core.execution.acceptance_mcp import start_acceptance_mcp_runtime
from jeeves_core.execution.agent.types import AgentBackend, AgentRequest, AgentResult
from jeeves_core.execution.finalization import (
    FINALIZATION_POST_REVIEW_ACTIONS,
    PostReviewAction,
    finalize_issue_after_review,
    issue_cycle_exhaustion_message,
    issue_open_acceptance_count,
    refresh_manifest_issue_acceptance_criteria,
    resume_post_review_cycle,
)
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.quality_gates import (
    InterruptedRunError,
    interrupt_guard,
    run_quality_gates_stage,
    run_resumed_quality_gates_before_review,
    teardown_interrupt_requested,
)
from jeeves_core.execution.resume import issue_heading_title, observer_issue_paths
from jeeves_core.execution.stages import (
    IterationStateMachine,
    StageSpec,
    StageState,
    build_stage_artifact_path,
    completed_stage_state,
    log_postcondition_result,
    observer_issue_metadata,
    record_postcondition_results,
    running_stage_state,
    stage_specs,
    validate_stage_postconditions,
)
from jeeves_core.execution.worktree import (
    WorktreeExecution,
)
from jeeves_core.issues.tracker import (
    IssueLifecycle,
    extract_issue_by_title,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError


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
    spec: StageSpec,
    issue_work_context: IssueWorkContext,
    issue_heading: str,
) -> str:
    issue_text = extract_issue_by_title(
        issue_work_context.editable_workfile, issue_heading
    )
    if issue_text is None:
        die(
            f"completed issue section disappeared before {spec.name}: {issue_heading}",
            classification="internal_error",
            issue_title=issue_heading_title(issue_heading)[1],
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
) -> None:
    manifest.record_issue_failure(
        issue_index,
        failure_category=failure_category,
        failure_message=failure_message,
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
    timing: Literal["before_stage", "after_stage"],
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


def run_stage(
    *,
    spec: StageSpec,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_work_context: IssueWorkContext,
    issue_heading: str,
    issue_title: str,
    issue_text: str,
    manifest: RunManifest,
    issue_index: int,
    observer: HarnessObserver,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    read_current_git_context: Callable[[Path | None], tuple[str, str]],
    resolve_repository_commit: Callable[[Path, str], str | None],
    current_git_branch: Callable[..., str],
    current_git_commit: Callable[..., str],
    invoke_git_reader: Callable[..., str | Path],
) -> None:
    original_issue_file, execution_issue_file = observer_issue_paths(
        manifest, issue_index, issue_file
    )
    metadata = observer_issue_metadata(manifest, issue_index)
    provider_name = cast(str | None, metadata["provider_name"])
    provider_issue_id = cast(str | None, metadata["provider_issue_id"])
    provider_issue_ref = cast(str | None, metadata["provider_issue_ref"])
    source_label = cast(str | None, metadata["source_label"])
    workfile_path = cast(Path | None, metadata["workfile_path"])
    persisted_result = manifest.load_persisted_stage_backend_result(
        issue_index, spec.name
    )
    attempt_number = (
        persisted_result.attempt_number
        if persisted_result is not None
        else manifest.stage_attempt_count(issue_index, spec.name) + 1
    )
    prompt_snapshot = (
        persisted_result.prompt_snapshot
        if persisted_result is not None
        else build_stage_artifact_path(
            tmp_dir,
            iteration_number,
            spec.artifact_slug,
            "prompt.md",
            attempt_number=attempt_number,
        )
    )
    output_tmp = (
        persisted_result.raw_output
        if persisted_result is not None
        else build_stage_artifact_path(
            tmp_dir,
            iteration_number,
            spec.artifact_slug,
            "output",
            attempt_number=attempt_number,
        )
    )
    prompt = spec.prompt_builder(config, issue_work_context, issue_text)
    if persisted_result is None:
        prompt_snapshot.write_text(prompt, encoding="utf-8")
        manifest.record_stage_start(
            issue_index,
            stage_name=spec.name,
            cycle_number=manifest.issue_current_cycle(issue_index),
            prompt_snapshot=prompt_snapshot,
            raw_output=output_tmp,
            attempt_number=attempt_number,
        )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="stage_started",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=issue_work_context,
            original_issue_file=original_issue_file,
            execution_issue_file=execution_issue_file,
            issue_title=issue_title,
            issue_heading=issue_heading,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path,
            stage_name=spec.name,
            status="started",
            artifact_paths=(prompt_snapshot, output_tmp),
            final_report_text=(
                persisted_result.final_report_text
                if persisted_result is not None
                else None
            ),
            reused_backend_result=persisted_result is not None,
        ),
    )

    stage_label = spec.name.capitalize()
    log.line(f"=== {stage_label} {iteration_number} ===")
    log.line(f"{stage_label} prompt: {prompt_snapshot}")
    log.line(f"{stage_label} output: {output_tmp}")
    if persisted_result is not None:
        log.line(
            f"{stage_label} reusing persisted backend result "
            f"from attempt {attempt_number}"
        )
    pre_stage_branch, pre_stage_commit = read_current_git_context(
        manifest.execution_cwd
    )
    stage_artifacts = (prompt_snapshot, output_tmp)

    with interrupt_guard(
        log,
        issue_heading=issue_heading,
        stage=spec.name,
        output_file=output_tmp,
        interruption_is_teardown_caused=interruption_is_teardown_caused,
    ):
        try:
            result = (
                AgentResult(
                    returncode=persisted_result.returncode,
                    report=persisted_result.final_report_text,
                    usage=persisted_result.usage,
                    elapsed_seconds=persisted_result.elapsed_seconds,
                )
                if persisted_result is not None
                else backend.run(
                    AgentRequest(
                        prompt=prompt,
                        report_prefixes=spec.expected_report_prefixes,
                        output_file=output_tmp,
                        cwd=manifest.execution_cwd,
                        timeline_event_recorder=(
                            lambda event_type, payload: manifest.emit_timeline_event(
                                event_type=event_type,
                                payload=payload,
                                issue_index=issue_index,
                                stage_name=spec.name,
                            )
                        ),
                        observer=observer,
                    )
                )
            )
        except JeevesExit as error:
            details = FailureDetails(
                classification=error.details.classification,
                message=error.details.message,
                issue_title=issue_title,
                stage=spec.name,
                artifact_paths=stage_artifacts + error.details.artifact_paths,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=None,
                final_report_text=None,
                parsed_report=None,
                usage=None,
                elapsed_seconds=None,
                failure_category=details.classification,
                failure_message=details.message,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    issue_file=issue_file,
                    issue_work_context=issue_work_context,
                    original_issue_file=original_issue_file,
                    execution_issue_file=execution_issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    provider_name=provider_name,
                    provider_issue_id=provider_issue_id,
                    provider_issue_ref=provider_issue_ref,
                    source_label=source_label,
                    workfile_path=workfile_path,
                    stage_name=spec.name,
                    status="failed",
                    artifact_paths=stage_artifacts + error.details.artifact_paths,
                    failure_category=details.classification,
                    failure_message=details.message,
                ),
            )
            raise JeevesExit(details) from error

        if persisted_result is None:
            manifest.record_stage_backend_result(
                issue_index,
                stage_name=spec.name,
                returncode=result.returncode,
                final_report_text=result.report,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
            )
        if result.returncode != 0:
            details = failure_details(
                classification="backend_run_failed",
                message=f"opencode {spec.name} failed while handling: {issue_heading}",
                issue_title=issue_title,
                stage=spec.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    issue_file=issue_file,
                    issue_work_context=issue_work_context,
                    original_issue_file=original_issue_file,
                    execution_issue_file=execution_issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    provider_name=provider_name,
                    provider_issue_id=provider_issue_id,
                    provider_issue_ref=provider_issue_ref,
                    source_label=source_label,
                    workfile_path=workfile_path,
                    stage_name=spec.name,
                    status="failed",
                    artifact_paths=stage_artifacts,
                    failure_category=details.classification,
                    failure_message=details.message,
                ),
            )
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )
        if result.report is None:
            details = failure_details(
                classification="missing_report",
                message=(
                    "opencode did not return a final report starting with "
                    f"'{spec.expected_report_prefixes[0]}' for: {issue_heading}"
                ),
                issue_title=issue_title,
                stage=spec.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=None,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    issue_file=issue_file,
                    issue_work_context=issue_work_context,
                    original_issue_file=original_issue_file,
                    execution_issue_file=execution_issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    provider_name=provider_name,
                    provider_issue_id=provider_issue_id,
                    provider_issue_ref=provider_issue_ref,
                    source_label=source_label,
                    workfile_path=workfile_path,
                    stage_name=spec.name,
                    status="failed",
                    artifact_paths=stage_artifacts,
                    failure_category=details.classification,
                    failure_message=details.message,
                ),
            )
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )

        try:
            parsed_report = spec.report_parser(result.report)
            validation_branch, validation_commit = (
                read_current_git_context(manifest.execution_cwd)
                if spec.name == "implementation"
                else (pre_stage_branch, pre_stage_commit)
            )
            spec.report_validator(
                parsed_report,
                issue_title,
                validation_branch,
                validation_commit,
                lambda candidate: resolve_repository_commit(
                    manifest.execution_cwd, candidate
                ),
            )
            postcondition_results = validate_stage_postconditions(
                spec=spec,
                parsed_report=parsed_report,
                issue_file=issue_file,
                issue_heading=issue_heading,
                issue_text=issue_text,
                manifest=manifest,
                issue_index=issue_index,
                current_git_branch=current_git_branch,
                current_git_commit=current_git_commit,
                invoke_git_reader=invoke_git_reader,
            )
        except (ReportParseError, ReportValidationError) as exc:
            classification = (
                "invalid_report"
                if isinstance(exc, ReportParseError)
                else "validation_failed"
            )
            details = failure_details(
                classification=classification,
                message=str(exc),
                issue_title=issue_title,
                stage=spec.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    issue_file=issue_file,
                    issue_work_context=issue_work_context,
                    original_issue_file=original_issue_file,
                    execution_issue_file=execution_issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    provider_name=provider_name,
                    provider_issue_id=provider_issue_id,
                    provider_issue_ref=provider_issue_ref,
                    source_label=source_label,
                    workfile_path=workfile_path,
                    stage_name=spec.name,
                    status="failed",
                    artifact_paths=stage_artifacts,
                    failure_category=details.classification,
                    failure_message=details.message,
                ),
            )
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )

        record_postcondition_results(manifest, issue_index, postcondition_results)
        for postcondition_result in postcondition_results:
            log_postcondition_result(log, postcondition_result)
        failed_postcondition = next(
            (result for result in postcondition_results if result.status == "failed"),
            None,
        )
        if failed_postcondition is not None:
            details = failure_details(
                classification="validation_failed",
                message=(
                    f"{spec.name} postcondition "
                    f"{failed_postcondition.category}: "
                    f"{failed_postcondition.message}"
                ),
                issue_title=issue_title,
                stage=spec.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    issue_file=issue_file,
                    issue_work_context=issue_work_context,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    provider_name=provider_name,
                    provider_issue_id=provider_issue_id,
                    provider_issue_ref=provider_issue_ref,
                    source_label=source_label,
                    workfile_path=workfile_path,
                    stage_name=spec.name,
                    status="failed",
                    artifact_paths=stage_artifacts,
                    failure_category=details.classification,
                    failure_message=details.message,
                ),
            )
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )

        final_report = format_report(
            result.report,
            result.usage,
            result.elapsed_seconds,
            line_formatter=lambda line: style(line, MUTED),
        )
        print(final_report, end="\n\n\n")
        log.line(f"{stage_label} token usage: {result.usage.summary()}")
        log.line(f"{stage_label} elapsed: {result.elapsed_seconds:.2f}s")
        spec.report_logger(log, parsed_report)
        manifest.record_stage_finish(
            issue_index,
            stage_name=spec.name,
            status="completed",
            returncode=result.returncode,
            final_report_text=result.report,
            parsed_report=parsed_report,
            usage=result.usage,
            elapsed_seconds=result.elapsed_seconds,
            canonical_commit=(
                validation_commit if spec.name == "implementation" else None
            ),
        )
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="stage_finished",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                iteration_number=iteration_number,
                issue_file=issue_file,
                issue_work_context=issue_work_context,
                original_issue_file=original_issue_file,
                execution_issue_file=execution_issue_file,
                issue_title=issue_title,
                issue_heading=issue_heading,
                provider_name=provider_name,
                provider_issue_id=provider_issue_id,
                provider_issue_ref=provider_issue_ref,
                source_label=source_label,
                workfile_path=workfile_path,
                stage_name=spec.name,
                status="completed",
                artifact_paths=stage_artifacts,
            ),
        )
        enforce_budget_checks(
            config=config,
            log=log,
            manifest=manifest,
            observer=observer,
            issue_index=issue_index,
            issue_title=issue_title,
            issue_file=issue_file,
            iteration_number=iteration_number,
            stage_name=spec.name,
            timing="after_stage",
            stage_usage=result.usage,
        )


def run_selected_iteration(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_work_context: IssueWorkContext,
    issue_text: str,
    issue_heading: str,
    selected_issue_title: str,
    manifest: RunManifest,
    issue_index: int,
    start_stage_index: int,
    state_before_resume: StageState | None,
    observer: HarnessObserver,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
    post_review_action: PostReviewAction | None = None,
    post_review_target_cycle: int | None = None,
    provider_request_error_message: Callable[[Config, ProviderHttpError], str],
    stage_index_by_name: Callable[[str], int],
    read_current_git_context: Callable[[Path | None], tuple[str, str]],
    resolve_repository_commit: Callable[[Path, str], str | None],
    current_git_branch: Callable[..., str],
    current_git_commit: Callable[..., str],
    invoke_git_reader: Callable[..., str | Path],
    emit_failure_event: Callable[..., None],
    emit_interruption_event: Callable[..., None],
) -> None:
    metadata = observer_issue_metadata(manifest, issue_index)
    state_machine = IterationStateMachine(
        selected_issue_title,
        issue_heading,
        issue_file,
        issue_work_context,
        *observer_issue_paths(manifest, issue_index, issue_file),
        cast(str | None, metadata["provider_name"]),
        cast(str | None, metadata["provider_issue_id"]),
        cast(str | None, metadata["provider_issue_ref"]),
        cast(str | None, metadata["source_label"]),
        cast(Path | None, metadata["workfile_path"]),
        log,
        manifest,
        issue_index,
        iteration_number,
        observer,
        state=state_before_resume,
    )
    lifecycle = issue_lifecycle or IssueLifecycle()
    if state_before_resume is None:
        state_machine.transition("selected", stage_name="selection")
    print(style(issue_heading, BOLD))
    log.line(f"=== Iteration {iteration_number} ===")
    log.line(f"Issue: {issue_heading}")
    log.line(f"Issue file: {issue_file}")
    log.line(f"Original cwd: {manifest.cwd}")
    log.line(f"Execution cwd: {manifest.execution_cwd}")
    issue_entry = manifest.selected_issues[issue_index]
    log.line(f"Worktree branch: {issue_entry.get('worktree_branch')}")
    log.line(f"Original issue file: {issue_entry.get('original_issue_file')}")
    log.line(f"Execution issue file: {issue_entry.get('execution_issue_file')}")
    log.line(f"Temp dir: {tmp_dir}")
    if state_before_resume is not None:
        resume_stage = stage_specs()[start_stage_index].name
        if post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            resume_stage = "post_review_finalization"
        log.line(
            "Resume iteration: "
            f"iteration={iteration_number} "
            f"state={state_before_resume} stage={resume_stage}"
        )

    stage_issue_text = issue_text
    if state_before_resume == "review_done":
        if post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            finalize_issue_after_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=selected_issue_title,
                issue_file=issue_file,
                stage_issue_text=stage_issue_text,
                lifecycle=lifecycle,
                provider_request_error_message=provider_request_error_message,
            )
            return
        if post_review_action == "advance_cycle":
            resume_post_review_cycle(
                manifest=manifest,
                issue_index=issue_index,
                issue_title=selected_issue_title,
                target_cycle=post_review_target_cycle,
            )

    if (
        state_before_resume == "implementation_done"
        and start_stage_index == stage_index_by_name("review")
    ):
        run_resumed_quality_gates_before_review(
            config=config,
            log=log,
            tmp_dir=tmp_dir,
            iteration_number=iteration_number,
            issue_heading=issue_heading,
            issue_title=selected_issue_title,
            issue_file=issue_file,
            manifest=manifest,
            issue_index=issue_index,
            state_machine=state_machine,
            observer=observer,
            interruption_is_teardown_caused=interruption_is_teardown_caused,
            record_issue_failure=record_issue_failure,
            emit_interruption_event=emit_interruption_event,
            emit_failure_event=emit_failure_event,
            failure_details=failure_details,
            log_failure=log_failure,
        )

    with start_acceptance_mcp_runtime(manifest, issue_index) as acceptance_mcp_runtime:
        set_acceptance_mcp_url = getattr(backend, "set_acceptance_mcp_url", None)
        if callable(set_acceptance_mcp_url):
            set_acceptance_mcp_url(acceptance_mcp_runtime.url)
        try:
            stage_start_index = start_stage_index
            while True:
                cycle_advanced = False
                for spec in stage_specs()[stage_start_index:]:
                    try:
                        if (
                            spec.name == "implementation"
                            and manifest.issue_post_review_action(issue_index)
                            == "advance_cycle"
                        ):
                            manifest.clear_post_review_action(issue_index)
                        enforce_budget_checks(
                            config=config,
                            log=log,
                            manifest=manifest,
                            observer=observer,
                            issue_index=issue_index,
                            issue_title=selected_issue_title,
                            issue_file=issue_file,
                            iteration_number=iteration_number,
                            stage_name=spec.name,
                            timing="before_stage",
                        )
                        state_machine.transition(
                            running_stage_state(spec), stage_name=spec.name
                        )
                        if spec.requires_issue_reload:
                            stage_issue_text = load_stage_issue_text(
                                spec, issue_work_context, issue_heading
                            )
                        run_stage(
                            spec=spec,
                            config=config,
                            log=log,
                            tmp_dir=tmp_dir,
                            backend=backend,
                            iteration_number=iteration_number,
                            issue_file=issue_file,
                            issue_work_context=issue_work_context,
                            issue_heading=issue_heading,
                            issue_title=selected_issue_title,
                            issue_text=stage_issue_text,
                            manifest=manifest,
                            issue_index=issue_index,
                            observer=observer,
                            interruption_is_teardown_caused=interruption_is_teardown_caused,
                            read_current_git_context=read_current_git_context,
                            resolve_repository_commit=resolve_repository_commit,
                            current_git_branch=current_git_branch,
                            current_git_commit=current_git_commit,
                            invoke_git_reader=invoke_git_reader,
                        )
                        refresh_manifest_issue_acceptance_criteria(
                            manifest,
                            issue_index=issue_index,
                            issue_work_context=issue_work_context,
                            issue_heading=issue_heading,
                        )
                        if spec.name == "implementation":
                            run_quality_gates_stage(
                                config=config,
                                log=log,
                                tmp_dir=tmp_dir,
                                iteration_number=iteration_number,
                                issue_heading=issue_heading,
                                issue_title=selected_issue_title,
                                issue_file=issue_file,
                                manifest=manifest,
                                issue_index=issue_index,
                                state_machine=state_machine,
                                observer=observer,
                                interruption_is_teardown_caused=interruption_is_teardown_caused,
                                record_issue_failure=record_issue_failure,
                                emit_interruption_event=emit_interruption_event,
                                emit_failure_event=emit_failure_event,
                                failure_details=failure_details,
                                log_failure=log_failure,
                            )
                        state_machine.transition(
                            completed_stage_state(spec), stage_name=spec.name
                        )
                        if spec.name == "review":
                            open_count = issue_open_acceptance_count(
                                manifest, issue_index
                            )
                            current_cycle = manifest.issue_current_cycle(issue_index)
                            max_issue_cycles = manifest.issue_max_cycles(issue_index)
                            if open_count == 0:
                                finalize_issue_after_review(
                                    config=config,
                                    log=log,
                                    manifest=manifest,
                                    issue_index=issue_index,
                                    issue_title=selected_issue_title,
                                    issue_file=issue_file,
                                    stage_issue_text=stage_issue_text,
                                    lifecycle=lifecycle,
                                    provider_request_error_message=provider_request_error_message,
                                )
                            else:
                                if current_cycle >= max_issue_cycles:
                                    die(
                                        issue_cycle_exhaustion_message(
                                            issue_title=selected_issue_title,
                                            cycle_number=current_cycle,
                                            max_issue_cycles=max_issue_cycles,
                                            open_count=open_count,
                                        ),
                                        classification="issue_cycle_limit_reached",
                                        issue_title=selected_issue_title,
                                        stage=spec.name,
                                    )
                                manifest.record_post_review_action(
                                    issue_index,
                                    action="advance_cycle",
                                    target_cycle=current_cycle + 1,
                                )
                                next_cycle = manifest.advance_issue_cycle(issue_index)
                                log.line(
                                    "Acceptance criteria still open after review; "
                                    "continuing with cycle "
                                    f"{next_cycle}/{max_issue_cycles}"
                                )
                                stage_issue_text = load_stage_issue_text(
                                    stage_specs()[0], issue_work_context, issue_heading
                                )
                                stage_start_index = 0
                                cycle_advanced = True
                                break
                    except KeyboardInterrupt as exc:
                        record_interrupted_stage_if_started(
                            manifest, issue_index, spec.name
                        )
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="interrupted",
                            failure_message=f"interrupted during {spec.name}",
                        )
                        state_machine.transition("interrupted", stage_name=spec.name)
                        emit_interruption_event(
                            observer=observer,
                            manifest=manifest,
                            iteration_number=iteration_number,
                            issue_file=issue_file,
                            issue_work_context=issue_work_context,
                            issue_title=selected_issue_title,
                            stage_name=spec.name,
                            message=f"interrupted during {spec.name}",
                        )
                        raise InterruptedRunError(
                            issue_heading=issue_heading,
                            stage=spec.name,
                            teardown_caused=teardown_interrupt_requested(
                                interruption_is_teardown_caused
                            ),
                        ) from exc
                    except InterruptedRunError as error:
                        if error.stage == "quality_gates":
                            raise
                        record_interrupted_stage_if_started(
                            manifest, issue_index, spec.name
                        )
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="interrupted",
                            failure_message=f"interrupted during {spec.name}",
                        )
                        state_machine.transition("interrupted", stage_name=spec.name)
                        emit_interruption_event(
                            observer=observer,
                            manifest=manifest,
                            iteration_number=iteration_number,
                            issue_file=issue_file,
                            issue_work_context=issue_work_context,
                            issue_title=selected_issue_title,
                            stage_name=spec.name,
                            message=f"interrupted during {spec.name}",
                        )
                        raise
                    except JeevesExit as error:
                        if error.details.stage == "quality_gates":
                            raise
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category=error.details.classification
                            or "internal_error",
                            failure_message=error.details.message,
                        )
                        state_machine.transition("failed", stage_name=spec.name)
                        emit_failure_event(
                            observer=observer,
                            manifest=manifest,
                            iteration_number=iteration_number,
                            issue_file=issue_file,
                            issue_work_context=issue_work_context,
                            issue_title=selected_issue_title,
                            stage_name=spec.name,
                            classification=error.details.classification,
                            message=error.details.message,
                            artifact_paths=error.details.artifact_paths,
                        )
                        raise
                    except SystemExit:
                        state_machine.transition("failed", stage_name=spec.name)
                        raise
                    except Exception as error:
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="internal_error",
                            failure_message=f"internal harness error: {error}",
                        )
                        state_machine.transition("failed", stage_name=spec.name)
                        emit_failure_event(
                            observer=observer,
                            manifest=manifest,
                            iteration_number=iteration_number,
                            issue_file=issue_file,
                            issue_work_context=issue_work_context,
                            issue_title=selected_issue_title,
                            stage_name=spec.name,
                            classification="internal_error",
                            message=f"internal harness error: {error}",
                        )
                        raise
                if not cycle_advanced:
                    return
        finally:
            if callable(set_acceptance_mcp_url):
                set_acceptance_mcp_url(None)
