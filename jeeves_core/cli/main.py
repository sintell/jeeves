from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path

import jeeves_core.cli.tui_runner as tui_runner_module
from jeeves_core.cli.args import (
    config_from_resume_manifest,
    format_path,
    load_resume_manifest,
    parse_args,
    validate_budget_float,
)
from jeeves_core.cli.dry_run import DryRunPlan
from jeeves_core.cli.startup_recovery import (
    StartupRecoveryQueue as _StartupRecoveryQueue,
)
from jeeves_core.cli.startup_recovery import (
    audit_startup_issue_locks as _audit_startup_issue_locks_impl,
)
from jeeves_core.cli.startup_recovery import (
    load_startup_recovery_queue,
    run_plain_startup_recovery_if_needed,
)
from jeeves_core.cli.startup_recovery import (
    stale_startup_issue_locks as _stale_startup_issue_locks_impl,
)
from jeeves_core.cli.tui_runner import (
    BackendCancellationHandle,
    MissingTuiDependencyError,
    TuiWorkerResult,
)
from jeeves_core.cli.tui_runner import (
    TuiPlannedTaskRefresher as _TuiPlannedTaskRefresher,
)
from jeeves_core.cli.tui_runner import (
    load_build_harness_app as tui_load_build_harness_app,
)
from jeeves_core.cli.tui_runner import (
    run_with_tui as _run_with_tui_impl,
)
from jeeves_core.core.config import Config
from jeeves_core.core.errors import (
    FailureDetails,
    JeevesExit,
    die,
    format_exception_traceback,
    internal_harness_error_message,
)
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.redaction import build_redactor
from jeeves_core.core.tempfiles import RunArtifactLifecycle, make_temp_dir
from jeeves_core.execution.agent.opencode import (
    OpenCodeBackend,
    build_opencode_command,
    build_opencode_server_command,
)
from jeeves_core.execution.loop import (
    InterruptedRunError,
    ResumeValidationError,
    build_stage_artifact_path,
    issue_heading_title,
    issue_lock_manager,
    pipeline_stages,
    preview_large_no_planning_risk,
    run_loop,
    validate_resume_plan,
    worktree_issue_actionable_filter,
)
from jeeves_core.issues.local_provider import (
    build_local_issue_work_context,
    issue_source_description,
)
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.selection import (
    find_next_issue_for_planning,
    planned_issue_snapshot,
)

build_harness_app = None
StartupRecoveryQueue = _StartupRecoveryQueue


def _config_from_resume_manifest(*args, **kwargs):
    return config_from_resume_manifest(*args, **kwargs)


def _load_startup_recovery_queue(stale_locks):
    return load_startup_recovery_queue(stale_locks)


def _load_build_harness_app():
    if build_harness_app is not None:
        return build_harness_app
    return tui_load_build_harness_app()


def _sync_tui_runner_globals() -> None:
    setattr(tui_runner_module, "threading", threading)
    setattr(tui_runner_module, "TuiWorkerResult", TuiWorkerResult)
    setattr(
        tui_runner_module,
        "load_startup_recovery_queue",
        _load_startup_recovery_queue,
    )
    setattr(tui_runner_module, "stale_startup_issue_locks", _stale_startup_issue_locks)
    setattr(tui_runner_module, "load_build_harness_app", _load_build_harness_app)
    setattr(tui_runner_module, "build_harness_app", build_harness_app)
    setattr(tui_runner_module, "planned_issue_snapshot", planned_issue_snapshot)


class TuiPlannedTaskRefresher(_TuiPlannedTaskRefresher):
    def __init__(self, *args, **kwargs) -> None:
        _sync_tui_runner_globals()
        super().__init__(*args, **kwargs)


def emit_top_level_failure_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    log_path: Path,
    details: FailureDetails,
) -> None:
    if details.issue_title is not None or details.stage is not None:
        return
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="failure",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="failed",
            failure_category=details.classification,
            failure_message=details.message,
            artifact_paths=(
                manifest.path,
                manifest.timeline_path,
                log_path,
                *details.artifact_paths,
            ),
        ),
    )


def _resume_issue_lifecycle(
    config: Config,
    manifest: RunManifest,
) -> IssueLifecycle | None:
    rehydrate = getattr(config.issue_source, "resume_issue_lifecycle", None)
    if not callable(rehydrate):
        return None
    lifecycle = rehydrate(manifest)
    if lifecycle is None:
        return None
    if not isinstance(lifecycle, IssueLifecycle):
        raise TypeError("resume issue lifecycle must return IssueLifecycle or None")
    return lifecycle


def _stale_startup_issue_locks(repository_root: Path):
    return _stale_startup_issue_locks_impl(repository_root)


def audit_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
) -> None:
    stale_locks = _stale_startup_issue_locks(repository_root)
    return _audit_startup_issue_locks_impl(
        repository_root,
        observer=observer,
        stale_locks=stale_locks,
    )


def auto_resume_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
) -> None:
    stale_locks = _stale_startup_issue_locks(repository_root)
    if not stale_locks:
        return
    recovery_queue = load_startup_recovery_queue(stale_locks)
    if recovery_queue.actionable_locks:
        audit_startup_issue_locks(repository_root, observer=observer)
    for recovery in recovery_queue.recoveries:
        _run_configured_main(
            recovery.config,
            observer=observer,
            command_line_inputs=["--resume", str(recovery.manifest.path)],
        )


def _run_plain_startup_recovery_if_needed(
    config: Config,
    *,
    repository_root: Path,
    observer: HarnessObserver,
) -> None:
    run_plain_startup_recovery_if_needed(
        config,
        repository_root=repository_root,
        observer=observer,
        audit_startup_locks=audit_startup_issue_locks,
        auto_resume_locks=auto_resume_startup_issue_locks,
    )


def in_git_repository(cwd: Path) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=False,
        text=True,
        cwd=cwd,
    )
    return result.returncode == 0


def git_repository_root(cwd: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return Path(result.stdout.strip()).resolve()


def build_dry_run_plan(config: Config) -> DryRunPlan | None:
    from jeeves_core.cli.dry_run import build_dry_run_plan as build_dry_run_plan_impl

    return build_dry_run_plan_impl(
        config,
        cwd=Path.cwd(),
        load_resume_manifest=load_resume_manifest,
        validate_resume_plan=validate_resume_plan,
        find_next_issue_for_planning=find_next_issue_for_planning,
        issue_lock_manager=issue_lock_manager,
        worktree_issue_actionable_filter=worktree_issue_actionable_filter,
        git_repository_root=git_repository_root,
        issue_source_description=issue_source_description,
        pipeline_stages=pipeline_stages,
        build_stage_artifact_path=build_stage_artifact_path,
        build_opencode_command=build_opencode_command,
        build_opencode_server_command=build_opencode_server_command,
        issue_heading_title=issue_heading_title,
        build_local_issue_work_context=build_local_issue_work_context,
        die=die,
    )


def print_dry_run_plan(config: Config) -> None:
    from jeeves_core.cli.dry_run import print_dry_run_plan as print_dry_run_plan_impl

    return print_dry_run_plan_impl(
        config,
        build_dry_run_plan=build_dry_run_plan,
        issue_source_description=issue_source_description,
        format_path=format_path,
    )


def validate_runtime_issue_source_support(config: Config) -> None:
    if (
        config.issue_source.is_local
        or config.issue_source.github is not None
        or config.issue_source.forgejo is not None
        or config.issue_source.jira is not None
    ):
        return
    die(
        "remote issue provider execution is not implemented yet for "
        f"{config.issue_source.provider_definition.label}; use --issues-file "
        "or --issues-dir for execution and dry-run",
        classification="invalid_config",
    )


def validate_config(config: Config) -> None:
    if not in_git_repository(Path.cwd()):
        die(
            "current working directory is not inside a git repository: "
            f"{format_path(Path.cwd())}"
        )
    if config.github is not None:
        if not os.environ.get(config.github.token_env):
            die(
                f"GitHub token env is not set: {config.github.token_env}",
                classification="invalid_config",
            )
    elif config.forgejo is not None:
        if not os.environ.get(config.forgejo.token_env):
            die(
                f"Forgejo token env is not set: {config.forgejo.token_env}",
                classification="invalid_config",
            )
    elif config.jira is not None:
        if os.environ.get(config.jira.bearer_token_env):
            pass
        elif not os.environ.get(config.jira.username_env):
            die(
                f"JIRA username env is not set: {config.jira.username_env}",
                classification="invalid_config",
            )
        elif not os.environ.get(config.jira.token_env):
            die(
                f"JIRA token env is not set: {config.jira.token_env}",
                classification="invalid_config",
            )
    elif config.issue_source.issues_file is not None:
        if not config.issue_source.issues_file.is_file() or not os.access(
            config.issue_source.issues_file,
            os.R_OK,
        ):
            die(
                "issues file is not readable: "
                f"{format_path(config.issue_source.issues_file)}"
            )
    elif config.issue_source.issues_dir is not None:
        if not config.issue_source.issues_dir.is_dir() or not os.access(
            config.issue_source.issues_dir,
            os.R_OK | os.X_OK,
        ):
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
        try:
            next(config.issue_source.issues_dir.iterdir(), None)
        except OSError:
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
    else:
        die("exactly one issue source/provider is required")
    if shutil.which("opencode") is None:
        die("opencode is not available on PATH")

    budgets = config.runtime.budgets
    validate_budget_float("max stage cost", budgets.max_stage_cost)
    validate_budget_float("max run cost", budgets.max_run_cost)
    validate_budget_float("token price per million", budgets.token_price_per_million)
    if (
        budgets.max_stage_cost is not None or budgets.max_run_cost is not None
    ) and budgets.token_price_per_million is None:
        die(
            "cost budgets require --token-price-per-million pricing",
            classification="invalid_config",
        )
    if config.runtime.worktree.cleanup and config.runtime.worktree.root_dir is None:
        die(
            "--cleanup-worktree requires --worktree-dir",
            classification="invalid_config",
        )
    if (
        config.runtime.dry_run_artifact_dir is not None
        and config.runtime.dry_run_artifact_dir.exists()
        and not config.runtime.dry_run_artifact_dir.is_dir()
    ):
        die(
            "--dry-run-artifact-dir must point to a directory path",
            classification="invalid_config",
        )
    try:
        build_redactor(config.runtime.redaction_patterns)
    except re.error as error:
        die(
            f"invalid redaction pattern: {error}",
            classification="invalid_config",
        )


def _run_configured_main(
    config: Config,
    *,
    observer: HarnessObserver,
    command_line_inputs: list[str] | None = None,
    cancellation_handle: BackendCancellationHandle | None = None,
) -> int:
    validate_runtime_issue_source_support(config)
    if command_line_inputs is None:
        command_line_inputs = list(sys.argv[1:])
    log_file = Path.cwd() / "jeeves.log"
    repository_root = git_repository_root(Path.cwd())
    resume_manifest = (
        load_resume_manifest(config.runtime.resume_manifest)
        if config.runtime.resume_manifest is not None
        else None
    )
    risk = preview_large_no_planning_risk(
        config,
        repository_root=repository_root,
        manifest=resume_manifest,
    )
    if risk is not None:
        die(risk.warning_message, classification="risky_no_planning")

    redactor = build_redactor(config.runtime.redaction_patterns)
    artifact_lifecycle = (
        None
        if resume_manifest is not None
        else make_temp_dir(repository_root, config.runtime.keep_temp)
    )
    temp_dir_context: nullcontext[Path] | RunArtifactLifecycle
    if resume_manifest is not None:
        temp_dir_context = nullcontext(resume_manifest.artifact_dir)
    else:
        assert artifact_lifecycle is not None
        temp_dir_context = artifact_lifecycle
    with temp_dir_context as tmp_dir, LogWriter(log_file, redactor=redactor) as log:
        manifest = resume_manifest or RunManifest(
            tmp_dir,
            cwd=Path.cwd(),
            execution_cwd=Path.cwd(),
            command_line_inputs=command_line_inputs,
            repository_root=repository_root,
            worktree_path=config.runtime.worktree.root_dir,
            worktree_cleanup=config.runtime.worktree.cleanup,
            redactor=redactor,
        )
        if artifact_lifecycle is not None:
            mark_manifest_created = getattr(
                artifact_lifecycle,
                "mark_manifest_created",
                None,
            )
            if callable(mark_manifest_created):
                mark_manifest_created()
        manifest.set_redactor(redactor)
        if resume_manifest is None:
            manifest.record_issue_source_config(config.issue_source)
            manifest.record_pull_request_provider_config(config.pull_request_provider)
            manifest.record_opencode_config(config.opencode)
        issue_lifecycle = (
            _resume_issue_lifecycle(config, manifest)
            if resume_manifest is not None
            else None
        )
        if resume_manifest is None:
            manifest.record_budget_config(
                budgets={
                    "max_stage_tokens": config.runtime.budgets.max_stage_tokens,
                    "max_run_tokens": config.runtime.budgets.max_run_tokens,
                    "max_stage_cost": config.runtime.budgets.max_stage_cost,
                    "max_run_cost": config.runtime.budgets.max_run_cost,
                    "token_price_per_million": (
                        config.runtime.budgets.token_price_per_million
                    ),
                }
            )
            manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
        resume_plan = None
        if resume_manifest is not None:
            try:
                resume_plan = validate_resume_plan(config, manifest)
            except ResumeValidationError as error:
                details = FailureDetails(
                    classification=error.classification,
                    message=error.detail,
                )
                manifest.mark_finished(
                    status="failed",
                    completed_iterations=manifest.completed_iterations,
                    failure_category=details.classification,
                    failure_message=details.message,
                )
                emit_top_level_failure_event(
                    observer=observer,
                    manifest=manifest,
                    log_path=log.path,
                    details=details,
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="session_finished",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="failed",
                        failure_category=details.classification,
                        failure_message=details.message,
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
                die(details.message, classification=details.classification)
            manifest.mark_running()
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="session_started",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="running",
                artifact_paths=(manifest.path, manifest.timeline_path, log.path),
            ),
        )
        completed = 0
        try:
            with OpenCodeBackend(
                config.runtime,
                config.opencode,
                log,
                tmp_dir,
                observer,
            ) as backend:
                setattr(backend, "observer", observer)
                if cancellation_handle is not None:
                    cancellation_handle.bind(backend)
                try:
                    if (
                        cancellation_handle is not None
                        and cancellation_handle.requested
                    ):
                        raise KeyboardInterrupt

                    def interruption_is_teardown_caused() -> bool:
                        return bool(
                            cancellation_handle is not None
                            and cancellation_handle.requested
                        )

                    if issue_lifecycle is None:
                        completed = run_loop(
                            config,
                            log,
                            tmp_dir,
                            backend,
                            manifest,
                            resume_plan,
                            interruption_is_teardown_caused=(
                                interruption_is_teardown_caused
                            ),
                        )
                    else:
                        completed = run_loop(
                            config,
                            log,
                            tmp_dir,
                            backend,
                            manifest,
                            resume_plan,
                            interruption_is_teardown_caused=(
                                interruption_is_teardown_caused
                            ),
                            issue_lifecycle=issue_lifecycle,
                        )
                finally:
                    if cancellation_handle is not None:
                        cancellation_handle.unbind(backend)
        except InterruptedRunError as error:
            manifest.mark_finished(
                status="interrupted",
                completed_iterations=completed,
                failure_category="interrupted",
                failure_message=error.message(),
            )
            log.line(
                FailureDetails(
                    classification="interrupted",
                    message=error.message(),
                ).log_message()
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="session_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="interrupted",
                    failure_category="interrupted",
                    failure_message=error.message(),
                    artifact_paths=(manifest.path, manifest.timeline_path, log.path),
                ),
            )
            raise
        except KeyboardInterrupt as error:
            manifest.mark_finished(
                status="interrupted",
                completed_iterations=completed,
                failure_category="interrupted",
                failure_message="interrupted",
            )
            log.line(
                FailureDetails(
                    classification="interrupted",
                    message="interrupted",
                ).log_message()
            )
            for event_type in ("interruption", "session_finished"):
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type=event_type,
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="interrupted",
                        failure_category="interrupted",
                        failure_message="interrupted",
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
            raise InterruptedRunError(
                teardown_caused=(
                    cancellation_handle is not None and cancellation_handle.requested
                )
            ) from error
        except JeevesExit as error:
            if cancellation_handle is not None and cancellation_handle.requested:
                raise InterruptedRunError(teardown_caused=True) from error
            manifest.mark_finished(
                status="failed",
                completed_iterations=completed,
                failure_category=error.details.classification,
                failure_message=error.details.message,
            )
            emit_top_level_failure_event(
                observer=observer,
                manifest=manifest,
                log_path=log.path,
                details=error.details,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="session_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="failed",
                    failure_category=error.details.classification,
                    failure_message=error.details.message,
                    artifact_paths=(
                        manifest.path,
                        manifest.timeline_path,
                        log.path,
                        *error.details.artifact_paths,
                    ),
                ),
            )
            raise
        except Exception as error:
            if cancellation_handle is not None and cancellation_handle.requested:
                raise InterruptedRunError(teardown_caused=True) from error
            details = FailureDetails(
                classification="internal_error",
                message=internal_harness_error_message(error),
            )
            manifest.mark_finished(
                status="failed",
                completed_iterations=completed,
                failure_category=details.classification,
                failure_message=details.message,
            )
            log.line(details.log_message())
            log.line("Internal exception traceback:")
            for line in format_exception_traceback(error).splitlines():
                log.line(line)
            emit_top_level_failure_event(
                observer=observer,
                manifest=manifest,
                log_path=log.path,
                details=details,
            )
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="session_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="failed",
                    failure_category=details.classification,
                    failure_message=details.message,
                    artifact_paths=(manifest.path, manifest.timeline_path, log.path),
                ),
            )
            die(details.message, classification=details.classification)
        except BaseException:
            manifest.mark_finished(status="failed", completed_iterations=completed)
            raise

        manifest.mark_finished(status="completed", completed_iterations=completed)
        log.line(f"Completed iterations: {completed}")
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="session_finished",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="completed",
                artifact_paths=(manifest.path, manifest.timeline_path, log.path),
            ),
        )
        if artifact_lifecycle is not None:
            mark_successful = getattr(artifact_lifecycle, "mark_successful", None)
            if callable(mark_successful):
                mark_successful()
    return 0


def run_with_tui(
    config: Config,
    *,
    observer: HarnessObserver,
    command_line_inputs: list[str],
) -> int:
    _sync_tui_runner_globals()
    return _run_with_tui_impl(
        config,
        observer=observer,
        command_line_inputs=command_line_inputs,
        git_repository_root=git_repository_root,
        run_configured_main=_run_configured_main,
        load_resume_manifest=load_resume_manifest,
        audit_startup_issue_locks=audit_startup_issue_locks,
    )


def main(
    argv: list[str] | None = None,
    *,
    observer: HarnessObserver = NO_OP_HARNESS_OBSERVER,
) -> int:
    config = parse_args(argv)
    try:
        validate_config(config)
        validate_runtime_issue_source_support(config)
        repository_root = git_repository_root(Path.cwd())
        display_mode = config.runtime.resolved_display_mode(
            stdout_isatty=sys.stdout.isatty()
        )
        if display_mode != "tui":
            _run_plain_startup_recovery_if_needed(
                config,
                repository_root=repository_root,
                observer=observer,
            )
        if config.runtime.dry_run:
            print_dry_run_plan(config)
            return 0

        command_line_inputs = list(sys.argv[1:] if argv is None else argv)
        if display_mode == "tui":
            try:
                return run_with_tui(
                    config,
                    observer=observer,
                    command_line_inputs=command_line_inputs,
                )
            except MissingTuiDependencyError:
                if config.runtime.display_mode != "auto":
                    die(
                        "Textual is required for TUI mode; install project "
                        "dependencies with 'poetry install' or run with --no-tui",
                        classification="missing_dependency",
                    )
                print(
                    "jeeves: Textual is not installed; falling back to plain output",
                    file=sys.stderr,
                )
                _run_plain_startup_recovery_if_needed(
                    config,
                    repository_root=repository_root,
                    observer=observer,
                )
        return _run_configured_main(
            config,
            observer=observer,
            command_line_inputs=command_line_inputs,
        )
    except InterruptedRunError as error:
        die(error.message(), classification="interrupted")
    except Exception as error:
        die(
            internal_harness_error_message(error),
            classification="internal_error",
        )
