from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from jeeves_core.core.config import Config
from jeeves_core.core.errors import (
    FailureDetails,
    JeevesExit,
    die,
    format_exception_traceback,
    internal_harness_error_message,
)
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import (
    ReportParseError,
    ReportValidationError,
    format_report,
    int_value,
)
from jeeves_core.core.terminal import BOLD, MUTED, style
from jeeves_core.execution import iteration_support as iteration_support_module
from jeeves_core.execution.acceptance_mcp import start_acceptance_mcp_runtime
from jeeves_core.execution.agent.types import AgentResult
from jeeves_core.execution.contexts import (
    IssueExecutionContext,
    ObserverIssueContext,
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.finalization import (
    FINALIZATION_POST_REVIEW_ACTIONS,
    finalize_issue_after_review,
    finalize_issue_after_skipped_review,
    refresh_manifest_issue_acceptance_criteria,
    resume_post_review_cycle,
)
from jeeves_core.execution.git_safety import (
    ISSUE_WORKFILE_SNAPSHOT_ARTIFACT,
    allowed_dirty_issue_paths,
    background_issue_source_paths,
    changed_files_since_commit,
    ensure_changed_files_match,
    ensure_clean_worktree,
    owned_dirty_issue_paths,
)
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.iteration_support import (
    enforce_budget_checks,
    failure_details,
    log_failure,
    record_interrupted_stage_if_started,
    record_issue_failure,
)
from jeeves_core.execution.prompt_renderer import render_prompt_template
from jeeves_core.execution.quality_gates import (
    InterruptedRunError,
    interrupt_guard,
    teardown_interrupt_requested,
)
from jeeves_core.execution.stages import (
    IterationStateMachine,
    PipelineCursor,
    PipelineStage,
    StageArtifactReference,
    StageCompletionContext,
    StageDispatchContext,
    StageLoopContext,
    StageOutcome,
    StageRecoveryContext,
    StageRunContext,
    build_stage_artifact_path,
    log_postcondition_result,
    pipeline_stages,
    record_postcondition_results,
    validate_stage_postconditions,
)
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.issues.parsing import extract_issue_by_title
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.persistence.stage_artifacts import StageArtifactStore
from jeeves_core.persistence.stage_usage_summary import (
    format_stage_usage_summary_log_line,
    read_stage_usage_summary,
)


@dataclass(frozen=True)
class CompletedStageRun:
    result: AgentResult
    parsed_report: object
    canonical_commit: str | None
    artifact_paths: tuple[Path, ...]


def _recorded_issue_path(manifest: RunManifest, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else manifest.artifact_dir / path


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _active_task_issue_context(
    *, manifest: RunManifest, issue_index: int, fallback_issue: ObserverIssueContext
) -> ObserverIssueContext:
    issue_entry = manifest.selected_issues[issue_index]
    issue_file = _recorded_issue_path(
        manifest,
        issue_entry.get("execution_issue_file") or issue_entry.get("issue_file"),
    ) or fallback_issue.issue_file
    issue_work_context = local_issue_work_context(issue_file)
    issue_title = str(issue_entry.get("issue_title") or fallback_issue.issue_title)
    issue_heading = fallback_issue.issue_heading
    same_parent_file = _same_file(issue_file, fallback_issue.issue_file)
    if issue_file.exists():
        stored_heading = issue_entry.get("issue_heading")
        issue_text = None
        if same_parent_file and isinstance(stored_heading, str) and stored_heading:
            issue_text = extract_issue_by_title(issue_file, stored_heading)
        if issue_text is None and (
            not same_parent_file
            or fallback_issue.original_issue_file is not None
        ):
            issue_text = issue_file.read_text(encoding="utf-8")
        if issue_text is not None:
            first_line = issue_text.splitlines()[0:1]
            if first_line:
                issue_heading = first_line[0]
                stripped_heading = issue_heading.lstrip("#").strip()
                if ": " in stripped_heading:
                    issue_title = stripped_heading.split(": ", 1)[1]
                elif stripped_heading:
                    issue_title = stripped_heading
    workfile_path = _recorded_issue_path(manifest, issue_entry.get("workfile_path"))
    return ObserverIssueContext(
        issue_file=issue_file,
        issue_work_context=issue_work_context,
        issue_title=issue_title,
        issue_heading=issue_heading,
        original_issue_file=fallback_issue.original_issue_file,
        execution_issue_file=issue_file,
        provider_name=fallback_issue.provider_name,
        provider_issue_id=fallback_issue.provider_issue_id,
        provider_issue_ref=fallback_issue.provider_issue_ref,
        source_label=fallback_issue.source_label,
        workfile_path=workfile_path,
    )


def _refresh_state_machine_issue(
    state_machine: IterationStateMachine, issue: ObserverIssueContext
) -> None:
    object.__setattr__(state_machine, "issue_title", issue.issue_title)
    object.__setattr__(state_machine, "issue_heading", issue.issue_heading)
    object.__setattr__(state_machine, "issue_file", issue.issue_file)
    object.__setattr__(state_machine, "issue_work_context", issue.issue_work_context)
    object.__setattr__(state_machine, "workfile_path", issue.workfile_path)
    object.__setattr__(
        state_machine, "execution_issue_file", issue.execution_issue_file
    )


def _record_issue_workfile_snapshot(
    *,
    manifest: RunManifest,
    issue_index: int,
    stage_name: str,
    issue_file: Path,
    artifact_store: StageArtifactStore,
) -> None:
    snapshot_path = artifact_store.write_text(
        f"{ISSUE_WORKFILE_SNAPSHOT_ARTIFACT}.md",
        issue_file.read_text(encoding="utf-8"),
        atomic=True,
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name=stage_name,
        artifact_name=ISSUE_WORKFILE_SNAPSHOT_ARTIFACT,
        artifact_path=snapshot_path,
    )


def _usage_summary_token_usage(summary: dict[str, object]) -> dict[str, int] | None:
    token_fields = (
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "cache_write_tokens",
        "cache_read_tokens",
    )
    if not summary:
        return None
    token_usage: dict[str, int] = {}
    for field_name in token_fields:
        value = summary.get(field_name)
        if value is None:
            return None
        token_usage[field_name] = int_value(value)
    return token_usage


def _emit_stage_finished_event(
    *,
    manifest: RunManifest,
    stage: PipelineStage,
    issue: ObserverIssueContext,
    observer: HarnessObserver,
    iteration_number: int,
    status: str,
    failure_category: str | None = None,
    failure_message: str | None = None,
    artifact_paths: tuple[Path, ...],
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="stage_finished",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            **issue.event_kwargs(),
            stage_name=stage.name,
            status=status,
            artifact_paths=artifact_paths,
            failure_category=failure_category,
            failure_message=failure_message,
        ),
    )


def _log_stage_usage_summary(
    log: LogWriter, manifest: RunManifest, issue_index: int, stage_name: str
) -> None:
    summary_path = manifest.stage_artifact_path(
        issue_index, stage_name, "usage_summary_json"
    )
    summary = read_stage_usage_summary(summary_path)
    if summary is None:
        return
    log.line(format_stage_usage_summary_log_line(summary))


def run_stage(
    *, stage: PipelineStage, context: StageExecutionContext, issue_text: str
) -> CompletedStageRun:
    config = context.config
    log = context.log
    tmp_dir = context.tmp_dir
    backend = context.backend
    issue_context = context.issue
    issue = issue_context.issue
    manifest = issue_context.manifest
    issue_index = issue_context.issue_index
    iteration_number = issue_context.iteration_number
    observer = context.runtime.observer
    persisted_result = manifest.load_persisted_stage_backend_result(
        issue_index, stage.name
    )
    prior_stage_entry = manifest.latest_stage_entry_for_cycle(
        issue_index,
        stage.name,
        manifest.issue_current_cycle(issue_index),
    )
    attempt_number = (
        persisted_result.attempt_number
        if persisted_result is not None
        else manifest.stage_attempt_count(issue_index, stage.name) + 1
    )
    artifact_store = (
        StageArtifactStore(persisted_result.attempt_dir)
        if persisted_result is not None
        else StageArtifactStore.for_attempt(
            tmp_dir,
            iteration_number,
            stage.artifact_slug,
            attempt_number=attempt_number,
        )
    )
    prompt_snapshot = (
        persisted_result.prompt_snapshot
        if persisted_result is not None
        else artifact_store.path(
            build_stage_artifact_path(
                tmp_dir,
                iteration_number,
                stage.artifact_slug,
                "prompt.md",
                attempt_number=attempt_number,
            ).name
        )
    )
    output_tmp = (
        persisted_result.raw_output
        if persisted_result is not None
        else artifact_store.path(
            build_stage_artifact_path(
                tmp_dir,
                iteration_number,
                stage.artifact_slug,
                "output",
                attempt_number=attempt_number,
            ).name
        )
    )
    recovery_context = _stage_recovery_context(
        manifest=manifest,
        issue_index=issue_index,
        stage=stage,
        prior_stage_entry=prior_stage_entry,
        attempt_number=attempt_number,
        git=context.git,
    )
    dispatch_context = StageDispatchContext(
        config=config,
        log=log,
        tmp_dir=tmp_dir,
        issue_work_context=issue.issue_work_context,
        issue_title=issue.issue_title,
        issue_heading=issue.issue_heading,
        issue_file=issue.issue_file,
        manifest=manifest,
        issue_index=issue_index,
        iteration_number=iteration_number,
        stage_name=stage.name,
        attempt_number=attempt_number,
        output_file=output_tmp,
        observer=observer,
        recovery_context=recovery_context,
        interruption_is_teardown_caused=context.runtime.interruption_is_teardown_caused,
    )
    prepared_run = stage.runner.prepare_run(dispatch_context, issue_text)
    if persisted_result is None:
        artifact_store.ensure_exists()
        input_path = artifact_store.write_json(
            "input.json", prepared_run.input_payload,
            atomic=True,
        )
        prompt_snapshot = artifact_store.write_text(
            prompt_snapshot.name, prepared_run.prompt, atomic=True
        )
        recovery_path = artifact_store.write_text(
            "recovery.md",
            render_prompt_template(
                "_stage_recovery.md.j2",
                {"recovery_context": recovery_context},
            )
            if recovery_context is not None
            else "Recovery context not needed for first attempt.\n",
            atomic=True,
        )
        manifest.record_stage_start(
            issue_index,
            stage_name=stage.name,
            stage_kind=stage.runner.kind,
            selected_model=prepared_run.selected_model,
            cycle_number=manifest.issue_current_cycle(issue_index),
            attempt_dir=artifact_store.attempt_dir,
            artifacts={
                "input": input_path,
                "output": output_tmp,
                "prompt": prompt_snapshot,
                "recovery": recovery_path,
            },
            attempt_number=attempt_number,
        )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="stage_started",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            **issue.event_kwargs(),
            stage_name=stage.name,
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

    stage_label = stage.name.capitalize()
    log.line(f"=== {stage_label} {iteration_number} ===")
    log.line(f"{stage_label} prompt: {prompt_snapshot}")
    log.line(f"{stage_label} output: {output_tmp}")
    if persisted_result is not None:
        log.line(
            f"{stage_label} reusing persisted backend result "
            f"from attempt {attempt_number}"
        )
    pre_stage_branch, pre_stage_commit = context.git.read_current_context(
        manifest.execution_cwd
    )
    stage_artifacts = (prompt_snapshot, output_tmp)

    with interrupt_guard(
        log,
        issue_heading=issue.issue_heading,
        stage=stage.name,
        output_file=output_tmp,
        interruption_is_teardown_caused=context.runtime.interruption_is_teardown_caused,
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
                else stage.runner.execute(
                    backend=backend,
                    prepared_run=prepared_run,
                    dispatch_context=dispatch_context,
                )
            )
        except JeevesExit as error:
            details = FailureDetails(
                classification=error.details.classification,
                message=error.details.message,
                issue_title=issue.issue_title,
                stage=stage.name,
                artifact_paths=stage_artifacts + error.details.artifact_paths,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=stage.name,
                status="failed",
                returncode=error.details.backend_returncode,
                final_report_text=None,
                parsed_report=None,
                usage=error.details.backend_usage,
                elapsed_seconds=error.details.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            _log_stage_usage_summary(log, manifest, issue_index, stage.name)
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    **issue.event_kwargs(),
                    stage_name=stage.name,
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
                stage_name=stage.name,
                returncode=result.returncode,
                final_report_text=result.report,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
            )
        parsed_report: object | None = None
        if result.returncode != 0:
            details = failure_details(
                classification="backend_run_failed",
                message=(
                    f"opencode {stage.name} failed while handling: "
                    f"{issue.issue_heading}"
                ),
                issue_title=issue.issue_title,
                stage=stage.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=stage.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=parsed_report,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            _log_stage_usage_summary(log, manifest, issue_index, stage.name)
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    **issue.event_kwargs(),
                    stage_name=stage.name,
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
                    f"'{prepared_run.expected_report_prefixes[0]}' "
                    f"for: {issue.issue_heading}"
                ),
                issue_title=issue.issue_title,
                stage=stage.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=stage.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=None,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            _log_stage_usage_summary(log, manifest, issue_index, stage.name)
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    **issue.event_kwargs(),
                    stage_name=stage.name,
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
            post_stage_branch, post_stage_commit = context.git.read_current_context(
                manifest.execution_cwd
            )
            run_context = StageRunContext(
                config=config,
                issue_work_context=issue.issue_work_context,
                issue_title=issue.issue_title,
                issue_heading=issue.issue_heading,
                issue_file=issue.issue_file,
                issue_text=issue_text,
                manifest=manifest,
                issue_index=issue_index,
                resolve_commit=lambda candidate: context.git.resolve_repository_commit(
                    manifest.execution_cwd, candidate
                ),
                current_git_branch=context.git.current_branch,
                current_git_commit=context.git.current_commit,
                invoke_git_reader=context.git.invoke_reader,
                pre_stage_branch=pre_stage_branch,
                pre_stage_commit=pre_stage_commit,
                post_stage_branch=post_stage_branch,
                post_stage_commit=post_stage_commit,
                recovery_context=recovery_context,
            )
            stage_result = stage.runner.evaluate_report(
                result.report,
                run_context,
            )
            parsed_report = stage_result.parsed_report
            postcondition_results = validate_stage_postconditions(
                stage=stage,
                context=run_context,
                parsed_report=parsed_report,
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
                issue_title=issue.issue_title,
                stage=stage.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index=issue_index,
                stage_name=stage.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            _log_stage_usage_summary(log, manifest, issue_index, stage.name)
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    **issue.event_kwargs(),
                    stage_name=stage.name,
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
                    f"{stage.name} postcondition "
                    f"{failed_postcondition.category}: "
                    f"{failed_postcondition.message}"
                ),
                issue_title=issue.issue_title,
                stage=stage.name,
                artifact_paths=stage_artifacts,
            )
            log_failure(log, details)
            manifest.record_stage_finish(
                issue_index,
                stage_name=stage.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=parsed_report,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
                failure_category=details.classification,
                failure_message=details.message,
            )
            _log_stage_usage_summary(log, manifest, issue_index, stage.name)
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="stage_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=iteration_number,
                    **issue.event_kwargs(),
                    stage_name=stage.name,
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
        stage.runner.report_logger(log, parsed_report)
        _record_issue_workfile_snapshot(
            manifest=manifest,
            issue_index=issue_index,
            stage_name=stage.name,
            issue_file=issue.issue_work_context.editable_workfile,
            artifact_store=artifact_store,
        )
        manifest.record_stage_finish(
            issue_index,
            stage_name=stage.name,
            status="completed",
            returncode=result.returncode,
            final_report_text=result.report,
            parsed_report=parsed_report,
            usage=result.usage,
            elapsed_seconds=result.elapsed_seconds,
            canonical_commit=stage_result.canonical_commit,
        )
        _log_stage_usage_summary(log, manifest, issue_index, stage.name)
        if stage.name == "implementation" and manifest.issue_git_safety_enforced(
            issue_index
        ):
            base_commit = manifest.issue_base_commit(issue_index)
            if base_commit is not None:
                issue_entry = manifest.selected_issues[issue_index]
                manifest.record_implementation_changed_files(
                    issue_index,
                    changed_files=changed_files_since_commit(
                        manifest.repository_root,
                        manifest.execution_cwd,
                        base_commit=base_commit,
                        ignored_paths=background_issue_source_paths(
                            config.issue_source,
                            repository_root=manifest.repository_root,
                            cwd=manifest.execution_cwd,
                            selected_paths=allowed_dirty_issue_paths(issue_entry),
                        ),
                    ),
                    base_commit=base_commit,
                )
        enforce_budget_checks(
            config=config,
            log=log,
            manifest=manifest,
            observer=observer,
            issue_index=issue_index,
            issue_title=issue.issue_title,
            issue_file=issue.issue_file,
            iteration_number=iteration_number,
            stage_name=stage.name,
            timing="after_stage",
            stage_usage=result.usage,
        )
        return CompletedStageRun(
            result=result,
            parsed_report=parsed_report,
            canonical_commit=stage_result.canonical_commit,
            artifact_paths=stage_artifacts,
        )


def _stage_recovery_context(
    *,
    manifest: RunManifest,
    issue_index: int,
    stage: PipelineStage,
    prior_stage_entry: dict[str, object] | None,
    attempt_number: int,
    git: object,
) -> StageRecoveryContext | None:
    if stage.runner.kind != "model":
        return None
    if not isinstance(prior_stage_entry, dict):
        return _quality_gate_feedback_recovery_context(
            manifest=manifest,
            issue_index=issue_index,
            stage=stage,
            git=git,
        )
    prior_status = prior_stage_entry.get("status")
    prior_attempt_number = prior_stage_entry.get("attempt_number")
    artifacts = prior_stage_entry.get("artifacts")
    if not isinstance(prior_status, str) or not isinstance(prior_attempt_number, int):
        return None
    artifact_paths: list[StageArtifactReference] = []
    if isinstance(artifacts, dict):
        for name, path in artifacts.items():
            if isinstance(name, str) and isinstance(path, str):
                artifact_paths.append(StageArtifactReference(name=name, path=path))
    artifact_paths.sort(key=_recovery_artifact_sort_key)
    current_branch, current_commit = cast(Any, git).read_current_context(
        manifest.execution_cwd
    )
    issue_entry = manifest.selected_issues[issue_index]
    selected_branch = issue_entry.get("selected_branch")
    selected_commit = issue_entry.get("selected_commit")
    usage_summary = read_stage_usage_summary(
        manifest.stage_artifact_path(issue_index, stage.name, "usage_summary_json")
    )
    return StageRecoveryContext(
        stage_name=stage.name,
        prior_status=prior_status,
        prior_attempt_number=prior_attempt_number,
        artifact_paths=tuple(artifact_paths),
        base_git_branch=selected_branch if isinstance(selected_branch, str) else None,
        base_git_commit=selected_commit if isinstance(selected_commit, str) else None,
        current_git_branch=current_branch or None,
        current_git_commit=current_commit or None,
        token_usage=_usage_summary_token_usage(usage_summary or {}),
        largest_tool_output_source=(
            str(usage_summary.get("largest_tool_output_source"))
            if isinstance(usage_summary, dict)
            and isinstance(usage_summary.get("largest_tool_output_source"), str)
            else None
        ),
    )


def _quality_gate_feedback_recovery_context(
    *,
    manifest: RunManifest,
    issue_index: int,
    stage: PipelineStage,
    git: object,
) -> StageRecoveryContext | None:
    if stage.name != "implementation":
        return None
    current_cycle = manifest.issue_current_cycle(issue_index)
    if current_cycle <= 1:
        return None
    failed_cycle = current_cycle - 1
    failed_result = next(
        (
            result
            for result in reversed(manifest.quality_gate_results(issue_index))
            if result.get("cycle_number", 1) == failed_cycle
            and result.get("status") == "failed"
        ),
        None,
    )
    if failed_result is None:
        return None
    quality_gate_entry = manifest.latest_stage_entry_for_cycle(
        issue_index, "quality_gates", failed_cycle
    )
    if not isinstance(quality_gate_entry, dict):
        return None
    prior_attempt_number = quality_gate_entry.get("attempt_number")
    if not isinstance(prior_attempt_number, int):
        return None

    artifact_refs: dict[str, StageArtifactReference] = {}

    def add_artifact(name: str, value: object) -> None:
        if isinstance(value, str) and value:
            artifact_refs.setdefault(
                name, StageArtifactReference(name=name, path=value)
            )

    artifacts = quality_gate_entry.get("artifacts")
    if isinstance(artifacts, dict):
        for name in (
            "recovery_summary_md",
            "recovery_summary_json",
            "feedback",
            "checkpoints",
            "gate_01_summary_md",
            "gate_01_summary_json",
            "gate_01_stdout",
            "gate_01_stderr",
            "result",
        ):
            add_artifact(name, artifacts.get(name))
    add_artifact(
        "failed_gate_summary_markdown",
        failed_result.get("summary_markdown_path"),
    )
    add_artifact("failed_gate_summary_json", failed_result.get("summary_json_path"))
    add_artifact("failed_gate_stdout", failed_result.get("stdout_path"))
    add_artifact("failed_gate_stderr", failed_result.get("stderr_path"))
    diagnostic_lines = _quality_gate_feedback_diagnostic_lines(
        manifest, failed_result
    )

    current_branch, current_commit = cast(Any, git).read_current_context(
        manifest.execution_cwd
    )
    issue_entry = manifest.selected_issues[issue_index]
    selected_branch = issue_entry.get("selected_branch")
    selected_commit = issue_entry.get("selected_commit")
    return StageRecoveryContext(
        stage_name="quality_gates",
        prior_status="failed",
        prior_attempt_number=prior_attempt_number,
        artifact_paths=tuple(artifact_refs.values()),
        base_git_branch=selected_branch if isinstance(selected_branch, str) else None,
        base_git_commit=selected_commit if isinstance(selected_commit, str) else None,
        current_git_branch=current_branch or None,
        current_git_commit=current_commit or None,
        diagnostic_lines=diagnostic_lines,
    )


def _quality_gate_feedback_diagnostic_lines(
    manifest: RunManifest, failed_result: dict[str, object]
) -> tuple[str, ...]:
    command = failed_result.get("command")
    exit_code = failed_result.get("exit_code")
    lines: list[str] = []
    if isinstance(command, str) and command:
        lines.append(f"Command: {command}")
    if isinstance(exit_code, int):
        lines.append(f"Exit code: {exit_code}")
    summary_path = _recorded_issue_path(
        manifest, failed_result.get("summary_json_path")
    )
    if summary_path is None or not summary_path.exists():
        return tuple(lines)
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return tuple(lines)
    if not isinstance(summary, dict):
        return tuple(lines)
    excerpt_lines = summary.get("diagnostic_excerpt_lines")
    if not isinstance(excerpt_lines, list):
        return tuple(lines)
    lines.extend(line for line in excerpt_lines if isinstance(line, str) and line)
    return tuple(lines)


def _recovery_artifact_sort_key(
    artifact: StageArtifactReference,
) -> tuple[int, str, str]:
    if artifact.name in {"recovery_summary_md", "recovery_summary_json"}:
        return (0, artifact.name, artifact.path)
    if artifact.name == "output":
        return (3, artifact.name, artifact.path)
    if "summary" in artifact.name or artifact.name in {
        "final_report",
        "parsed_report",
        "result",
        "feedback",
        "checkpoints",
    }:
        return (1, artifact.name, artifact.path)
    return (2, artifact.name, artifact.path)


def _stages_for_backend(config: Config, backend: object) -> tuple[PipelineStage, ...]:
    if not config.runtime.planning_enabled:
        return _pipeline_stages()
    if callable(getattr(backend, "set_planning_mcp_context", None)) or callable(
        getattr(backend, "set_planning_mcp_url", None)
    ):
        return _pipeline_stages(include_planning=True)
    stages = _pipeline_stages()
    filtered = tuple(stage for stage in stages if stage.name != "planning")
    return filtered or stages


def _pipeline_stages(*, include_planning: bool = False) -> tuple[PipelineStage, ...]:
    try:
        return pipeline_stages(include_planning=include_planning)
    except TypeError:
        return pipeline_stages()


def _issue_uses_planning_pipeline(issue_entry: dict[str, object]) -> bool:
    stages = issue_entry.get("stages")
    if isinstance(stages, list) and any(
        isinstance(stage_entry, dict) and stage_entry.get("stage_name") == "planning"
        for stage_entry in stages
    ):
        return True
    cursor = issue_entry.get("pipeline_cursor")
    if isinstance(cursor, dict) and cursor.get("stage_name") == "planning":
        return True
    group = issue_entry.get("issue_group")
    if not isinstance(group, dict):
        return False
    parent_stages = group.get("parent_stages")
    if isinstance(parent_stages, list) and any(
        isinstance(stage_entry, dict)
        and stage_entry.get("stage_name") == "planning"
        for stage_entry in parent_stages
    ):
        return True
    parent_cursor = group.get("parent_pipeline_cursor")
    if (
        isinstance(parent_cursor, dict)
        and parent_cursor.get("stage_name") == "planning"
    ):
        return True
    return group.get("planning_decision") is not None


def _stage_name_at_index(
    stages: tuple[PipelineStage, ...], requested_index: int
) -> str | None:
    if requested_index < 0:
        return stages[0].name if stages else None
    if requested_index >= len(stages):
        return None
    return stages[requested_index].name


def _stage_index_for_backend(
    stages: tuple[PipelineStage, ...], requested_stage_name: str | None
) -> int:
    if requested_stage_name is None:
        return len(stages)
    for index, stage in enumerate(stages):
        if stage.name == requested_stage_name:
            return index
    if requested_stage_name == "planning":
        return 0
    return len(stages)


def _should_keep_planning_stage_for_atomic_task(
    manifest: RunManifest, issue_index: int, context: SelectedIterationContext
) -> bool:
    cursor = manifest.pipeline_cursor(issue_index)
    if (
        cursor is not None
        and cursor.stage_name == "planning"
        and cursor.status in {"running", "interrupted"}
    ):
        return True
    if context.state_before_resume is None:
        return False
    resume_stage = _stage_name_at_index(
        _pipeline_stages(include_planning=True),
        context.start_stage_index,
    )
    return resume_stage == "planning"


@contextmanager
def _acceptance_mcp_context(
    backend: object, manifest: RunManifest, issue_index: int
) -> Iterator[Callable[[str | None], None] | None]:
    set_acceptance_mcp_context = getattr(backend, "set_acceptance_mcp_context", None)
    if callable(set_acceptance_mcp_context):
        set_acceptance_mcp_context(manifest, issue_index)
        yield None
        return

    set_acceptance_mcp_url = getattr(backend, "set_acceptance_mcp_url", None)
    with start_acceptance_mcp_runtime(manifest, issue_index) as acceptance_mcp_runtime:
        if callable(set_acceptance_mcp_url):
            set_acceptance_mcp_url(acceptance_mcp_runtime.url)
        yield set_acceptance_mcp_url if callable(set_acceptance_mcp_url) else None


def run_selected_iteration(*, context: SelectedIterationContext) -> None:
    stage_context = context.stage
    config = stage_context.config
    log = stage_context.log
    tmp_dir = stage_context.tmp_dir
    manifest = stage_context.issue.manifest
    issue_index = stage_context.issue.issue_index
    iteration_number = stage_context.issue.iteration_number
    issue = stage_context.issue.issue
    observer = stage_context.runtime.observer
    backend = stage_context.backend
    stages = _stages_for_backend(config, backend)
    if manifest.current_issue_is_atomic_task(
        issue_index
    ) and not _should_keep_planning_stage_for_atomic_task(
        manifest, issue_index, context
    ):
        stages = tuple(stage for stage in stages if stage.name != "planning")
    issue_text = context.issue_text
    issue_file = issue.issue_file
    issue_work_context = issue.issue_work_context
    issue_heading = issue.issue_heading
    selected_issue_title = issue.issue_title
    parent_issue = issue
    state_machine = IterationStateMachine(
        selected_issue_title,
        issue_heading,
        issue_file,
        issue_work_context,
        issue.original_issue_file,
        issue.execution_issue_file,
        issue.provider_name,
        issue.provider_issue_id,
        issue.provider_issue_ref,
        issue.source_label,
        issue.workfile_path,
        log,
        manifest,
        issue_index,
        iteration_number,
        observer,
        state=context.state_before_resume,
    )
    lifecycle = context.issue_lifecycle or IssueLifecycle()
    if context.state_before_resume is None:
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
    recorded_stages = _pipeline_stages(
        include_planning=_issue_uses_planning_pipeline(issue_entry)
    )
    if context.state_before_resume is not None:
        resume_stage = _stage_name_at_index(recorded_stages, context.start_stage_index)
        if context.state_before_resume == "selected":
            resume_stage = _stage_name_at_index(stages, context.start_stage_index)
        if context.post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            resume_stage = "post_review_finalization"
        log.line(
            "Resume iteration: "
            f"iteration={iteration_number} "
            f"state={context.state_before_resume} stage={resume_stage}"
        )

    stage_issue_text = issue_text
    start_stage_name: str | None
    if context.state_before_resume == "review_done":
        if context.post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            finalize_issue_after_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=selected_issue_title,
                issue_file=issue_file,
                stage_issue_text=stage_issue_text,
                lifecycle=lifecycle,
                provider_request_error_message=context.provider_request_error_message,
            )
            return
        if context.post_review_action == "advance_cycle":
            resume_post_review_cycle(
                manifest=manifest,
                issue_index=issue_index,
                issue_title=selected_issue_title,
                target_cycle=context.post_review_target_cycle,
            )
            start_stage_name = "implementation"
        else:
            start_stage_name = _stage_name_at_index(
                recorded_stages, context.start_stage_index
            )
    elif context.state_before_resume == "review_skipped":
        start_stage_name = _stage_name_at_index(
            recorded_stages, context.start_stage_index
        )
        if context.post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            finalize_issue_after_skipped_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=selected_issue_title,
                issue_file=issue_file,
                stage_issue_text=stage_issue_text,
                lifecycle=lifecycle,
                provider_request_error_message=context.provider_request_error_message,
            )
            return
    elif context.state_before_resume == "selected":
        start_stage_name = _stage_name_at_index(stages, context.start_stage_index)
    elif context.state_before_resume is None:
        start_stage_name = _stage_name_at_index(stages, context.start_stage_index)
    else:
        start_stage_name = _stage_name_at_index(
            recorded_stages, context.start_stage_index
        )
    start_stage_index = _stage_index_for_backend(stages, start_stage_name)

    with _acceptance_mcp_context(
        backend, manifest, issue_index
    ) as set_acceptance_mcp_url:
        try:
            cursor = PipelineCursor(
                stages=stages, stage_index=start_stage_index
            )
            last_selected_task_id: str | None = None
            stage_issue_file: Path | None = issue_file
            while True:
                cycle_advanced = False
                for stage in cursor.remaining():
                    try:
                        active_issue = (
                            parent_issue
                            if stage.name == "planning"
                            else _active_task_issue_context(
                                manifest=manifest,
                                issue_index=issue_index,
                                fallback_issue=parent_issue,
                            )
                        )
                        if stage.name != "planning":
                            active_task_id = manifest.current_atomic_task_id(
                                issue_index
                            )
                            if active_task_id != last_selected_task_id:
                                emit_observer_event(
                                    observer,
                                    HarnessEvent(
                                        event_type="issue_selected",
                                        timestamp=utc_timestamp(),
                                        run_id=manifest.run_id,
                                        iteration_number=iteration_number,
                                        **active_issue.event_kwargs(),
                                        status="selected",
                                        artifact_paths=(
                                            manifest.path,
                                            manifest.timeline_path,
                                        ),
                                    ),
                                )
                                last_selected_task_id = active_task_id
                        _refresh_state_machine_issue(state_machine, active_issue)
                        if stage.name == "planning":
                            stage_issue_text = issue_text
                            stage_issue_file = parent_issue.issue_file
                        elif (
                            not stage.requires_issue_reload
                            and stage_issue_file != active_issue.issue_file
                        ):
                            stage_issue_text = (
                                iteration_support_module.load_stage_issue_text(
                                    stage,
                                    active_issue.issue_work_context,
                                    active_issue.issue_heading,
                                )
                            )
                            stage_issue_file = active_issue.issue_file
                        active_stage_context = StageExecutionContext(
                            config=stage_context.config,
                            log=stage_context.log,
                            tmp_dir=stage_context.tmp_dir,
                            backend=stage_context.backend,
                            issue=IssueExecutionContext(
                                iteration_number=iteration_number,
                                manifest=manifest,
                                issue_index=issue_index,
                                issue=active_issue,
                            ),
                            git=stage_context.git,
                            runtime=stage_context.runtime,
                        )
                        if manifest.issue_git_safety_enforced(issue_index):
                            issue_entry = manifest.selected_issues[issue_index]
                            implementation_changed_files = (
                                manifest.issue_implementation_changed_files(issue_index)
                            )
                            background_issue_paths = background_issue_source_paths(
                                config.issue_source,
                                repository_root=manifest.repository_root,
                                cwd=manifest.execution_cwd,
                                selected_paths=allowed_dirty_issue_paths(issue_entry),
                            )
                            allowed_dirty_paths = owned_dirty_issue_paths(
                                manifest, issue_index
                            )
                            if stage.name == "implementation":
                                allowed_dirty_paths = tuple(
                                    dict.fromkeys(
                                        (
                                            *implementation_changed_files,
                                            *allowed_dirty_paths,
                                            *background_issue_paths,
                                        )
                                    )
                                )
                            else:
                                allowed_dirty_paths = tuple(
                                    dict.fromkeys(
                                        (
                                            *implementation_changed_files,
                                            *allowed_dirty_paths,
                                            *background_issue_paths,
                                        )
                                    )
                                )
                            ensure_clean_worktree(
                                manifest.repository_root,
                                manifest.execution_cwd,
                                when=f"before {stage.name}",
                                allowed_dirty_paths=allowed_dirty_paths,
                            )
                            if stage.name != "implementation":
                                base_commit = manifest.issue_base_commit(issue_index)
                                if base_commit is not None:
                                    ensure_changed_files_match(
                                        manifest.repository_root,
                                        manifest.execution_cwd,
                                        base_commit=base_commit,
                                        expected_files=manifest.issue_implementation_changed_files(
                                            issue_index
                                        ),
                                        when=f"before {stage.name}",
                                        ignored_paths=background_issue_paths,
                                    )
                        if stage.before_run is not None:
                            stage.before_run(
                                StageLoopContext(
                                    manifest=manifest,
                                    issue_index=issue_index,
                                )
                            )
                        enforce_budget_checks(
                            config=config,
                            log=log,
                            manifest=manifest,
                            observer=observer,
                            issue_index=issue_index,
                            issue_title=selected_issue_title,
                            issue_file=active_issue.issue_file,
                            iteration_number=iteration_number,
                            stage_name=stage.name,
                            timing="before_stage",
                        )
                        state_machine.transition(
                            stage.running_state, stage_name=stage.name
                        )
                        if stage.requires_issue_reload:
                            stage_issue_text = (
                                iteration_support_module.load_stage_issue_text(
                                    stage,
                                    active_issue.issue_work_context,
                                    active_issue.issue_heading,
                                )
                            )
                            stage_issue_file = active_issue.issue_file
                        stage_run = run_stage(
                            stage=stage,
                            context=active_stage_context,
                            issue_text=stage_issue_text,
                        )
                        if stage.name != "planning":
                            refresh_manifest_issue_acceptance_criteria(
                                manifest,
                                issue_index=issue_index,
                                issue_work_context=active_issue.issue_work_context,
                                issue_heading=active_issue.issue_heading,
                            )
                        state_machine.transition(
                            stage.completed_state, stage_name=stage.name
                        )
                        outcome = (
                            stage.on_completed(
                                StageCompletionContext(
                                    config=config,
                                    log=log,
                                    manifest=manifest,
                                    issue_index=issue_index,
                                    issue_title=selected_issue_title,
                                    issue_heading=active_issue.issue_heading,
                                    issue_file=active_issue.issue_file,
                                    issue_work_context=active_issue.issue_work_context,
                                    stage_issue_text=stage_issue_text,
                                    state_machine=state_machine,
                                    lifecycle=lifecycle,
                                    provider_request_error_message=context.provider_request_error_message,
                                )
                            )
                            if stage.on_completed is not None
                            else StageOutcome.completed()
                        )
                        if outcome.kind == "skip":
                            if outcome.state is not None:
                                state_machine.transition(
                                    outcome.state,
                                    stage_name=outcome.transition_stage_name
                                    or stage.name,
                                )
                            if outcome.stop_pipeline:
                                _emit_stage_finished_event(
                                    manifest=manifest,
                                    stage=stage,
                                    issue=active_issue,
                                    observer=observer,
                                    iteration_number=iteration_number,
                                    status="completed",
                                    artifact_paths=stage_run.artifact_paths,
                                )
                                return
                        elif outcome.kind == "failed":
                            message = outcome.failure_message or (
                                f"{stage.name} reported failed outcome"
                            )
                            artifact_paths = (
                                stage_run.artifact_paths + outcome.artifact_paths
                            )
                            manifest.record_stage_finish(
                                issue_index,
                                stage_name=stage.name,
                                status="failed",
                                returncode=stage_run.result.returncode,
                                final_report_text=stage_run.result.report,
                                parsed_report=stage_run.parsed_report,
                                usage=stage_run.result.usage,
                                elapsed_seconds=stage_run.result.elapsed_seconds,
                                canonical_commit=stage_run.canonical_commit,
                                failure_category=outcome.failure_category
                                or "stage_failed",
                                failure_message=message,
                            )
                            _log_stage_usage_summary(
                                log, manifest, issue_index, stage.name
                            )
                            _emit_stage_finished_event(
                                manifest=manifest,
                                stage=stage,
                                issue=active_issue,
                                observer=observer,
                                iteration_number=iteration_number,
                                status="failed",
                                failure_category=outcome.failure_category
                                or "stage_failed",
                                failure_message=message,
                                artifact_paths=artifact_paths,
                            )
                            record_issue_failure(
                                manifest,
                                issue_index,
                                failure_category=outcome.failure_category
                                or "stage_failed",
                                failure_message=message,
                                stage_name=outcome.transition_stage_name
                                or stage.name,
                            )
                            state_machine.transition(
                                "failed",
                                stage_name=outcome.transition_stage_name or stage.name,
                            )
                            if callable(stage_context.runtime.emit_failure_event):
                                stage_context.runtime.emit_failure_event(
                                    observer=observer,
                                    manifest=manifest,
                                    iteration_number=iteration_number,
                                    issue_file=active_issue.issue_file,
                                    issue_work_context=active_issue.issue_work_context,
                                    issue_title=selected_issue_title,
                                    stage_name=(
                                        outcome.transition_stage_name or stage.name
                                    ),
                                    classification=outcome.failure_category,
                                    message=message,
                                    artifact_paths=outcome.artifact_paths,
                                )
                            die(
                                message,
                                classification=outcome.failure_category
                                or "stage_failed",
                                issue_title=selected_issue_title,
                                stage=outcome.transition_stage_name or stage.name,
                                artifact_paths=outcome.artifact_paths,
                            )
                        elif outcome.kind == "interrupted":
                            message = outcome.failure_message or (
                                f"interrupted during {stage.name}"
                            )
                            manifest.record_stage_finish(
                                issue_index,
                                stage_name=stage.name,
                                status="interrupted",
                                returncode=stage_run.result.returncode,
                                final_report_text=stage_run.result.report,
                                parsed_report=stage_run.parsed_report,
                                usage=stage_run.result.usage,
                                elapsed_seconds=stage_run.result.elapsed_seconds,
                                canonical_commit=stage_run.canonical_commit,
                                failure_category="interrupted",
                                failure_message=message,
                            )
                            _log_stage_usage_summary(
                                log, manifest, issue_index, stage.name
                            )
                            _emit_stage_finished_event(
                                manifest=manifest,
                                stage=stage,
                                issue=active_issue,
                                observer=observer,
                                iteration_number=iteration_number,
                                status="interrupted",
                                failure_category="interrupted",
                                failure_message=message,
                                artifact_paths=stage_run.artifact_paths,
                            )
                            record_issue_failure(
                                manifest,
                                issue_index,
                                failure_category="interrupted",
                                failure_message=message,
                                stage_name=outcome.transition_stage_name
                                or stage.name,
                            )
                            state_machine.transition(
                                "interrupted",
                                stage_name=outcome.transition_stage_name or stage.name,
                            )
                            if callable(stage_context.runtime.emit_interruption_event):
                                stage_context.runtime.emit_interruption_event(
                                    observer=observer,
                                    manifest=manifest,
                                    iteration_number=iteration_number,
                                    issue_file=active_issue.issue_file,
                                    issue_work_context=active_issue.issue_work_context,
                                    issue_title=selected_issue_title,
                                    stage_name=(
                                        outcome.transition_stage_name or stage.name
                                    ),
                                    message=message,
                                )
                            raise InterruptedRunError(
                                issue_heading=active_issue.issue_heading,
                                stage=outcome.transition_stage_name or stage.name,
                                teardown_caused=teardown_interrupt_requested(
                                    stage_context.runtime.interruption_is_teardown_caused
                                ),
                            )
                        elif outcome.kind in {"branch", "retry"}:
                            _emit_stage_finished_event(
                                manifest=manifest,
                                stage=stage,
                                issue=active_issue,
                                observer=observer,
                                iteration_number=iteration_number,
                                status="completed",
                                artifact_paths=stage_run.artifact_paths,
                            )
                            next_stage_name = outcome.next_stage_name
                            if next_stage_name is None:
                                raise RuntimeError(
                                    "internal harness error: branch outcome "
                                    "missing stage"
                                )
                            if outcome.reload_issue_for_stage is not None:
                                reload_stage = next(
                                    planned_stage
                                    for planned_stage in pipeline_stages()
                                    if (
                                        planned_stage.name
                                        == outcome.reload_issue_for_stage
                                    )
                                )
                                stage_issue_text = (
                                    iteration_support_module.load_stage_issue_text(
                                        reload_stage,
                                        active_issue.issue_work_context,
                                        active_issue.issue_heading,
                                    )
                                )
                                stage_issue_file = active_issue.issue_file
                            cursor.jump_to(next_stage_name)
                            cycle_advanced = True
                            break
                        if outcome.stop_pipeline:
                            _emit_stage_finished_event(
                                manifest=manifest,
                                stage=stage,
                                issue=active_issue,
                                observer=observer,
                                iteration_number=iteration_number,
                                status="completed",
                                artifact_paths=stage_run.artifact_paths,
                            )
                            return
                        _emit_stage_finished_event(
                            manifest=manifest,
                            stage=stage,
                            issue=active_issue,
                            observer=observer,
                            iteration_number=iteration_number,
                            status="completed",
                            artifact_paths=stage_run.artifact_paths,
                        )
                        cursor.advance()
                    except KeyboardInterrupt as exc:
                        record_interrupted_stage_if_started(
                            manifest, issue_index, stage.name
                        )
                        _log_stage_usage_summary(log, manifest, issue_index, stage.name)
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="interrupted",
                            failure_message=f"interrupted during {stage.name}",
                            stage_name=stage.name,
                        )
                        state_machine.transition("interrupted", stage_name=stage.name)
                        if callable(stage_context.runtime.emit_interruption_event):
                            stage_context.runtime.emit_interruption_event(
                                observer=observer,
                                manifest=manifest,
                                iteration_number=iteration_number,
                                issue_file=active_issue.issue_file,
                                issue_work_context=active_issue.issue_work_context,
                                issue_title=selected_issue_title,
                                stage_name=stage.name,
                                message=f"interrupted during {stage.name}",
                            )
                        raise InterruptedRunError(
                            issue_heading=active_issue.issue_heading,
                            stage=stage.name,
                            teardown_caused=teardown_interrupt_requested(
                                stage_context.runtime.interruption_is_teardown_caused
                            ),
                        ) from exc
                    except InterruptedRunError:
                        if state_machine.state == "interrupted":
                            raise
                        record_interrupted_stage_if_started(
                            manifest, issue_index, stage.name
                        )
                        _log_stage_usage_summary(log, manifest, issue_index, stage.name)
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="interrupted",
                            failure_message=f"interrupted during {stage.name}",
                            stage_name=stage.name,
                        )
                        state_machine.transition("interrupted", stage_name=stage.name)
                        if callable(stage_context.runtime.emit_interruption_event):
                            stage_context.runtime.emit_interruption_event(
                                observer=observer,
                                manifest=manifest,
                                iteration_number=iteration_number,
                                issue_file=active_issue.issue_file,
                                issue_work_context=active_issue.issue_work_context,
                                issue_title=selected_issue_title,
                                stage_name=stage.name,
                                message=f"interrupted during {stage.name}",
                            )
                        raise
                    except JeevesExit as error:
                        if state_machine.state == "failed":
                            raise
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category=error.details.classification
                            or "internal_error",
                            failure_message=error.details.message,
                            stage_name=stage.name,
                        )
                        state_machine.transition("failed", stage_name=stage.name)
                        if callable(stage_context.runtime.emit_failure_event):
                            stage_context.runtime.emit_failure_event(
                                observer=observer,
                                manifest=manifest,
                                iteration_number=iteration_number,
                                issue_file=active_issue.issue_file,
                                issue_work_context=active_issue.issue_work_context,
                                issue_title=selected_issue_title,
                                stage_name=stage.name,
                                classification=error.details.classification,
                                message=error.details.message,
                                artifact_paths=error.details.artifact_paths,
                            )
                        raise
                    except SystemExit:
                        state_machine.transition("failed", stage_name=stage.name)
                        raise
                    except Exception as error:
                        message = internal_harness_error_message(error)
                        log.line(message)
                        log.line("Internal exception traceback:")
                        for line in format_exception_traceback(error).splitlines():
                            log.line(line)
                        record_issue_failure(
                            manifest,
                            issue_index,
                            failure_category="internal_error",
                            failure_message=message,
                            stage_name=stage.name,
                        )
                        state_machine.transition("failed", stage_name=stage.name)
                        if callable(stage_context.runtime.emit_failure_event):
                            stage_context.runtime.emit_failure_event(
                                observer=observer,
                                manifest=manifest,
                                iteration_number=iteration_number,
                                issue_file=active_issue.issue_file,
                                issue_work_context=active_issue.issue_work_context,
                                issue_title=selected_issue_title,
                                stage_name=stage.name,
                                classification="internal_error",
                                message=message,
                            )
                        raise
                if not cycle_advanced:
                    return
        finally:
            if callable(set_acceptance_mcp_url):
                set_acceptance_mcp_url(None)
