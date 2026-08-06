from __future__ import annotations

from collections.abc import Callable
from typing import cast

from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.core.observer import (
    HarnessEvent,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import (
    ReportParseError,
    ReportValidationError,
    format_report,
)
from jeeves_core.core.terminal import BOLD, MUTED, style
from jeeves_core.execution.acceptance_mcp import start_acceptance_mcp_runtime
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.contexts import (
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.finalization import (
    FINALIZATION_POST_REVIEW_ACTIONS,
    finalize_issue_after_review,
    finalize_issue_after_skipped_review,
    issue_cycle_exhaustion_message,
    issue_open_acceptance_count,
    refresh_manifest_issue_acceptance_criteria,
    resume_post_review_cycle,
)
from jeeves_core.execution.iteration_support import (
    enforce_budget_checks,
    failure_details,
    load_stage_issue_text,
    log_failure,
    record_interrupted_stage_if_started,
    record_issue_failure,
)
from jeeves_core.execution.quality_gates import (
    InterruptedRunError,
    interrupt_guard,
    run_quality_gates_stage,
    run_resumed_quality_gates_before_review,
    teardown_interrupt_requested,
)
from jeeves_core.execution.stages import (
    IterationStateMachine,
    StageSpec,
    build_stage_artifact_path,
    completed_stage_state,
    log_postcondition_result,
    record_postcondition_results,
    running_stage_state,
    stage_specs,
    validate_stage_postconditions,
)
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.persistence.stage_artifacts import StageArtifactStore


def run_stage(
    *, spec: StageSpec, context: StageExecutionContext, issue_text: str
) -> None:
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
        issue_index, spec.name
    )
    attempt_number = (
        persisted_result.attempt_number
        if persisted_result is not None
        else manifest.stage_attempt_count(issue_index, spec.name) + 1
    )
    artifact_store = (
        StageArtifactStore(persisted_result.attempt_dir)
        if persisted_result is not None
        else StageArtifactStore.for_attempt(
            tmp_dir,
            iteration_number,
            spec.artifact_slug,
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
                spec.artifact_slug,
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
                spec.artifact_slug,
                "output",
                attempt_number=attempt_number,
            ).name
        )
    )
    prompt = spec.prompt_builder(config, issue.issue_work_context, issue_text)
    selected_model = config.opencode.model_for_stage(spec.name)
    if persisted_result is None:
        artifact_store.ensure_exists()
        input_path = artifact_store.write_json(
            "input.json",
            {
                "attempt_number": attempt_number,
                "cycle_number": manifest.issue_current_cycle(issue_index),
                "issue_file": str(issue.issue_file),
                "issue_heading": issue.issue_heading,
                "issue_title": issue.issue_title,
                "iteration_number": iteration_number,
                "selected_model": selected_model,
                "stage_kind": "model",
                "stage_name": spec.name,
            },
            atomic=True,
        )
        prompt_snapshot = artifact_store.write_text(
            prompt_snapshot.name, prompt, atomic=True
        )
        recovery_path = artifact_store.write_text(
            "recovery.md",
            "# Recovery\n\n"
            f"- Stage: {spec.name}\n"
            "- Status: running\n"
            f"- Attempt: {attempt_number}\n",
            atomic=True,
        )
        manifest.record_stage_start(
            issue_index,
            stage_name=spec.name,
            stage_kind="model",
            selected_model=selected_model,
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
    pre_stage_branch, pre_stage_commit = context.git.read_current_context(
        manifest.execution_cwd
    )
    stage_artifacts = (prompt_snapshot, output_tmp)

    with interrupt_guard(
        log,
        issue_heading=issue.issue_heading,
        stage=spec.name,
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
                else backend.run(
                    AgentRequest(
                        prompt=prompt,
                        report_prefixes=spec.expected_report_prefixes,
                        output_file=output_tmp,
                        model=selected_model,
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
                issue_title=issue.issue_title,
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
                    **issue.event_kwargs(),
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
                message=(
                    f"opencode {spec.name} failed while handling: "
                    f"{issue.issue_heading}"
                ),
                issue_title=issue.issue_title,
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
                    **issue.event_kwargs(),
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
                    f"'{spec.expected_report_prefixes[0]}' for: {issue.issue_heading}"
                ),
                issue_title=issue.issue_title,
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
                    **issue.event_kwargs(),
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
                context.git.read_current_context(manifest.execution_cwd)
                if spec.name == "implementation"
                else (pre_stage_branch, pre_stage_commit)
            )
            spec.report_validator(
                parsed_report,
                issue.issue_title,
                validation_branch,
                validation_commit,
                lambda candidate: context.git.resolve_repository_commit(
                    manifest.execution_cwd, candidate
                ),
            )
            postcondition_results = validate_stage_postconditions(
                spec=spec,
                parsed_report=parsed_report,
                issue_file=issue.issue_file,
                issue_heading=issue.issue_heading,
                issue_text=issue_text,
                manifest=manifest,
                issue_index=issue_index,
                current_git_branch=context.git.current_branch,
                current_git_commit=context.git.current_commit,
                invoke_git_reader=context.git.invoke_reader,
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
                    **issue.event_kwargs(),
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
                issue_title=issue.issue_title,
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
                    **issue.event_kwargs(),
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
                    **issue.event_kwargs(),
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
            issue_title=issue.issue_title,
            issue_file=issue.issue_file,
            iteration_number=iteration_number,
            stage_name=spec.name,
            timing="after_stage",
            stage_usage=result.usage,
        )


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
    issue_text = context.issue_text
    issue_file = issue.issue_file
    issue_work_context = issue.issue_work_context
    issue_heading = issue.issue_heading
    selected_issue_title = issue.issue_title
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
    if context.state_before_resume is not None:
        resume_stage = stage_specs()[context.start_stage_index].name
        if context.post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
            resume_stage = "post_review_finalization"
        log.line(
            "Resume iteration: "
            f"iteration={iteration_number} "
            f"state={context.state_before_resume} stage={resume_stage}"
        )

    stage_issue_text = issue_text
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
    elif context.state_before_resume == "review_skipped":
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

    if (
        context.state_before_resume == "implementation_done"
        and context.start_stage_index == context.stage_index_by_name("review")
    ):
        run_resumed_quality_gates_before_review(
            config=config,
            log=log,
            tmp_dir=tmp_dir,
            issue_heading=issue_heading,
            issue_title=selected_issue_title,
            state_machine=state_machine,
            execution_context=stage_context.issue,
            runtime=stage_context.runtime,
            record_issue_failure=record_issue_failure,
            failure_details=failure_details,
            log_failure=log_failure,
        )

    with start_acceptance_mcp_runtime(manifest, issue_index) as acceptance_mcp_runtime:
        set_acceptance_mcp_url = getattr(backend, "set_acceptance_mcp_url", None)
        if callable(set_acceptance_mcp_url):
            set_acceptance_mcp_url(acceptance_mcp_runtime.url)
        try:
            stage_start_index = context.start_stage_index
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
                            context=stage_context,
                            issue_text=stage_issue_text,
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
                                issue_heading=issue_heading,
                                issue_title=selected_issue_title,
                                state_machine=state_machine,
                                execution_context=stage_context.issue,
                                runtime=stage_context.runtime,
                                record_issue_failure=record_issue_failure,
                                failure_details=failure_details,
                                log_failure=log_failure,
                            )
                        state_machine.transition(
                            completed_stage_state(spec), stage_name=spec.name
                        )
                        if spec.name == "implementation":
                            implementation_commit = manifest.selected_issues[
                                issue_index
                            ].get("implementation_commit")
                            has_acceptance_state = bool(
                                manifest.issue_acceptance_records(issue_index)
                            )
                            open_count = issue_open_acceptance_count(
                                manifest, issue_index
                            )
                            if (
                                isinstance(implementation_commit, str)
                                and implementation_commit
                                and has_acceptance_state
                                and open_count == 0
                            ):
                                skip_reason = (
                                    "review skipped after implementation commit "
                                    "because quality gates passed and acceptance "
                                    "state is complete"
                                )
                                manifest.record_review_skipped(
                                    issue_index,
                                    reason=skip_reason,
                                    implementation_commit=implementation_commit,
                                )
                                log.line(
                                    "Skipping review after implementation: "
                                    "commit="
                                    f"{implementation_commit} reason={skip_reason}"
                                )
                                state_machine.transition(
                                    "review_skipped", stage_name="review"
                                )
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
                                    provider_request_error_message=context.provider_request_error_message,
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
                        cast(
                            Callable[..., None],
                            stage_context.runtime.emit_interruption_event,
                        )(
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
                                stage_context.runtime.interruption_is_teardown_caused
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
                        cast(
                            Callable[..., None],
                            stage_context.runtime.emit_interruption_event,
                        )(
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
                        cast(
                            Callable[..., None],
                            stage_context.runtime.emit_failure_event,
                        )(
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
                        cast(
                            Callable[..., None],
                            stage_context.runtime.emit_failure_event,
                        )(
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
