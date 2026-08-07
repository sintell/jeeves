from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from jeeves_core.core.config import Config
from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.execution.contexts import IssueExecutionContext, ObserverRuntimeContext
from jeeves_core.execution.stages import IterationStateMachine
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.persistence.stage_artifacts import StageArtifactStore


@dataclass
class InterruptedRunError(Exception):
    issue_heading: str | None = None
    stage: str | None = None
    teardown_caused: bool = False

    def message(self) -> str:
        details: list[str] = []
        if self.stage is not None:
            details.append(f"during {self.stage}")
        if self.issue_heading is not None:
            details.append(f"while handling {self.issue_heading}")
        if not details:
            return "interrupted"
        return "interrupted " + " ".join(details)


def teardown_interrupt_requested(
    interruption_is_teardown_caused: Callable[[], bool] | None,
) -> bool:
    return bool(
        interruption_is_teardown_caused is not None
        and interruption_is_teardown_caused()
    )


@contextmanager
def interrupt_guard(
    log: LogWriter,
    *,
    issue_heading: str,
    stage: str,
    output_file: Path,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
):
    try:
        yield
    except KeyboardInterrupt as exc:
        log_stage_interrupt(
            log, issue_heading=issue_heading, stage=stage, output_file=output_file
        )
        raise InterruptedRunError(
            issue_heading=issue_heading,
            stage=stage,
            teardown_caused=teardown_interrupt_requested(
                interruption_is_teardown_caused
            ),
        ) from exc


def build_quality_gate_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    attempt_number: int,
    gate_index: int,
    suffix: str,
) -> Path:
    attempt_segment = ""
    if attempt_number > 1:
        attempt_segment = f"-attempt-{attempt_number:02d}"
    artifact_name = (
        f"iteration-{iteration_number:03d}"
        f"-quality-gate{attempt_segment}-{gate_index:02d}.{suffix}"
    )
    return (
        tmp_dir
        / artifact_name
    )


def _stream_quality_gate_output(stream: IO[bytes], output_path: Path) -> None:
    with output_path.open("wb") as output:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                return
            output.write(chunk)
            output.flush()


def _signal_quality_gate_process_group(
    process: subprocess.Popen[bytes], signal_number: int, fallback: Callable[[], None]
) -> None:
    pid = getattr(process, "pid", None)
    if isinstance(pid, int):
        try:
            os.killpg(pid, signal_number)
            return
        except OSError:
            pass
    fallback()


def _stop_quality_gate_process(
    process: subprocess.Popen[bytes], *, timeout_seconds: float
) -> None:
    if process.poll() is not None:
        return

    _signal_quality_gate_process_group(process, signal.SIGTERM, process.terminate)
    try:
        process.wait(timeout=timeout_seconds)
        return
    except subprocess.TimeoutExpired:
        pass

    _signal_quality_gate_process_group(process, signal.SIGKILL, process.kill)
    process.wait()


def run_quality_gate_command(
    *,
    command: str,
    cwd: Path,
    stdout_path: Path,
    stderr_path: Path,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    poll_interval_seconds: float = 0.1,
    termination_timeout_seconds: float = 5.0,
) -> tuple[int, float]:
    started_at = time.perf_counter()
    process = subprocess.Popen(
        command,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stderr is not None

    stdout_thread = threading.Thread(
        target=_stream_quality_gate_output,
        args=(process.stdout, stdout_path),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_stream_quality_gate_output,
        args=(process.stderr, stderr_path),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    returncode: int | None = None

    try:
        while True:
            try:
                returncode = process.wait(timeout=poll_interval_seconds)
                break
            except subprocess.TimeoutExpired:
                returncode = process.poll()
                if returncode is not None:
                    break
                if teardown_interrupt_requested(interruption_is_teardown_caused):
                    _stop_quality_gate_process(
                        process, timeout_seconds=termination_timeout_seconds
                    )
                    raise InterruptedRunError(
                        stage="quality_gates", teardown_caused=True
                    )
                continue
    except KeyboardInterrupt:
        _stop_quality_gate_process(process, timeout_seconds=termination_timeout_seconds)
        raise
    finally:
        stdout_thread.join()
        stderr_thread.join()

    assert returncode is not None
    elapsed_seconds = time.perf_counter() - started_at
    return returncode, elapsed_seconds


def log_stage_interrupt(
    log: LogWriter, *, issue_heading: str, stage: str, output_file: Path | None = None
) -> None:
    message = f"Interrupted: stage={stage} issue={issue_heading}"
    if output_file is not None:
        message += f" output={output_file}"
    log.line(message)


def run_quality_gates(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    iteration_number: int,
    issue_title: str,
    manifest: RunManifest,
    issue_index: int,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    failure_details: Callable[..., FailureDetails],
    log_failure: Callable[[LogWriter, FailureDetails], None],
) -> None:
    commands = config.runtime.quality_gates
    if not commands:
        return

    cycle_number = manifest.issue_current_cycle(issue_index)
    attempt_number = manifest.stage_attempt_count(issue_index, "quality_gates") + 1
    quality_gate_store = StageArtifactStore.for_attempt(
        tmp_dir,
        iteration_number,
        "quality-gates",
        attempt_number=attempt_number,
    )
    recorded_results = [
        result
        for result in manifest.quality_gate_results(issue_index)
        if result.get("cycle_number", 1) == cycle_number
    ]
    if len(recorded_results) > len(commands):
        raise RuntimeError("manifest recorded more quality gates than configured")
    for gate_index, recorded_result in enumerate(recorded_results, start=1):
        recorded_command = recorded_result.get("command")
        recorded_status = recorded_result.get("status")
        if recorded_command != commands[gate_index - 1]:
            raise RuntimeError(
                "manifest quality gate command does not match configured order"
            )
        if recorded_status != "completed":
            raise RuntimeError(
                "manifest quality gate result is not resumable unless completed"
            )

    log.line(f"Quality gates configured: {len(commands)}")
    if recorded_results:
        log.line(
            f"Quality gates already completed: {len(recorded_results)}/{len(commands)}"
        )
    if manifest.latest_stage_entry_for_cycle(
        issue_index, "quality_gates", cycle_number
    ) is None:
        quality_gate_store.ensure_exists()
        input_path = quality_gate_store.write_json(
            "input.json",
            {
                "commands": list(commands),
                "cycle_number": cycle_number,
                "issue_title": issue_title,
                "iteration_number": iteration_number,
                "stage_kind": "procedural",
                "stage_name": "quality_gates",
            },
            atomic=True,
        )
        checkpoints_path = quality_gate_store.write_text(
            "checkpoints.jsonl", "", atomic=True
        )
        recovery_path = quality_gate_store.write_text(
            "recovery.md",
            "# Recovery\n\n- Stage: quality_gates\n- Status: running\n",
            atomic=True,
        )
        manifest.record_stage_start(
            issue_index,
            stage_name="quality_gates",
            stage_kind="procedural",
            cycle_number=cycle_number,
            attempt_dir=quality_gate_store.attempt_dir,
            artifacts={
                "input": input_path,
                "checkpoints": checkpoints_path,
                "recovery": recovery_path,
            },
            attempt_number=attempt_number,
        )
    for gate_index, command in enumerate(
        commands[len(recorded_results) :], start=len(recorded_results) + 1
    ):
        stdout_path = build_quality_gate_artifact_path(
            tmp_dir, iteration_number, attempt_number, gate_index, "stdout"
        )
        stderr_path = build_quality_gate_artifact_path(
            tmp_dir, iteration_number, attempt_number, gate_index, "stderr"
        )
        log.line(f"Quality gate {gate_index}/{len(commands)}: {command}")
        returncode, elapsed_seconds = run_quality_gate_command(
            command=command,
            cwd=manifest.execution_cwd,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            interruption_is_teardown_caused=interruption_is_teardown_caused,
        )
        status = "completed" if returncode == 0 else "failed"
        manifest.record_quality_gate_result(
            issue_index,
            cycle_number=cycle_number,
            command=command,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            exit_code=returncode,
            elapsed_seconds=elapsed_seconds,
            status=status,
        )
        log.line(
            "Quality gate result: "
            f"index={gate_index} exit_code={returncode} "
            f"elapsed_seconds={elapsed_seconds:.2f} "
            f"stdout={stdout_path} stderr={stderr_path}"
        )
        if returncode != 0:
            details = failure_details(
                classification="validation_failed",
                message=f"quality gate failed: {command} (exit {returncode})",
                issue_title=issue_title,
                stage="quality_gates",
                artifact_paths=(stdout_path, stderr_path),
            )
            log_failure(log, details)
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )
    manifest.record_stage_finish(
        issue_index,
        stage_name="quality_gates",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=None,
        usage=None,
        elapsed_seconds=None,
    )


def run_quality_gates_stage(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    issue_heading: str,
    issue_title: str,
    state_machine: IterationStateMachine,
    execution_context: IssueExecutionContext,
    runtime: ObserverRuntimeContext,
    record_issue_failure: Callable[..., None],
    failure_details: Callable[..., FailureDetails],
    log_failure: Callable[[LogWriter, FailureDetails], None],
) -> None:
    manifest = execution_context.manifest
    issue_index = execution_context.issue_index
    iteration_number = execution_context.iteration_number
    issue = execution_context.issue
    observer = runtime.observer
    emit_interruption_event = runtime.emit_interruption_event
    emit_failure_event = runtime.emit_failure_event
    assert emit_interruption_event is not None
    assert emit_failure_event is not None
    try:
        run_quality_gates(
            config=config,
            log=log,
            tmp_dir=tmp_dir,
            iteration_number=iteration_number,
            issue_title=issue_title,
            manifest=manifest,
            issue_index=issue_index,
            interruption_is_teardown_caused=runtime.interruption_is_teardown_caused,
            failure_details=failure_details,
            log_failure=log_failure,
        )
    except KeyboardInterrupt as exc:
        log_stage_interrupt(log, issue_heading=issue_heading, stage="quality_gates")
        manifest.record_stage_interrupted(
            issue_index,
            stage_name="quality_gates",
            failure_message="interrupted during quality_gates",
        )
        record_issue_failure(
            manifest,
            issue_index,
            failure_category="interrupted",
            failure_message="interrupted during quality_gates",
        )
        state_machine.transition("interrupted", stage_name="quality_gates")
        emit_interruption_event(
            observer=observer,
            manifest=manifest,
            iteration_number=iteration_number,
            issue_file=issue.issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            message="interrupted during quality_gates",
        )
        raise InterruptedRunError(
            issue_heading=issue_heading,
            stage="quality_gates",
            teardown_caused=teardown_interrupt_requested(
                runtime.interruption_is_teardown_caused
            ),
        ) from exc
    except InterruptedRunError:
        manifest.record_stage_interrupted(
            issue_index,
            stage_name="quality_gates",
            failure_message="interrupted during quality_gates",
        )
        record_issue_failure(
            manifest,
            issue_index,
            failure_category="interrupted",
            failure_message="interrupted during quality_gates",
        )
        state_machine.transition("interrupted", stage_name="quality_gates")
        emit_interruption_event(
            observer=observer,
            manifest=manifest,
            iteration_number=iteration_number,
            issue_file=issue.issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            message="interrupted during quality_gates",
        )
        raise
    except JeevesExit as error:
        manifest.record_stage_finish(
            issue_index,
            stage_name="quality_gates",
            status="failed",
            returncode=None,
            final_report_text=None,
            parsed_report=None,
            usage=None,
            elapsed_seconds=None,
            failure_category=error.details.classification or "internal_error",
            failure_message=error.details.message,
        )
        record_issue_failure(
            manifest,
            issue_index,
            failure_category=error.details.classification or "internal_error",
            failure_message=error.details.message,
        )
        state_machine.transition("failed", stage_name="quality_gates")
        emit_failure_event(
            observer=observer,
            manifest=manifest,
            iteration_number=iteration_number,
            issue_file=issue.issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            classification=error.details.classification,
            message=error.details.message,
            artifact_paths=error.details.artifact_paths,
        )
        raise
    except SystemExit:
        manifest.record_stage_finish(
            issue_index,
            stage_name="quality_gates",
            status="failed",
            returncode=None,
            final_report_text=None,
            parsed_report=None,
            usage=None,
            elapsed_seconds=None,
            failure_category="internal_error",
            failure_message="quality gates exited unexpectedly",
        )
        state_machine.transition("failed", stage_name="quality_gates")
        raise
    except Exception as error:
        manifest.record_stage_finish(
            issue_index,
            stage_name="quality_gates",
            status="failed",
            returncode=None,
            final_report_text=None,
            parsed_report=None,
            usage=None,
            elapsed_seconds=None,
            failure_category="internal_error",
            failure_message=f"internal harness error: {error}",
        )
        record_issue_failure(
            manifest,
            issue_index,
            failure_category="internal_error",
            failure_message=f"internal harness error: {error}",
        )
        state_machine.transition("failed", stage_name="quality_gates")
        emit_failure_event(
            observer=observer,
            manifest=manifest,
            iteration_number=iteration_number,
            issue_file=issue.issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            classification="internal_error",
            message=f"internal harness error: {error}",
        )
        raise


def run_resumed_quality_gates_before_review(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    issue_heading: str,
    issue_title: str,
    state_machine: IterationStateMachine,
    execution_context: IssueExecutionContext,
    runtime: ObserverRuntimeContext,
    record_issue_failure: Callable[..., None],
    failure_details: Callable[..., FailureDetails],
    log_failure: Callable[[LogWriter, FailureDetails], None],
) -> None:
    run_quality_gates_stage(
        config=config,
        log=log,
        tmp_dir=tmp_dir,
        issue_heading=issue_heading,
        issue_title=issue_title,
        state_machine=state_machine,
        execution_context=execution_context,
        runtime=runtime,
        record_issue_failure=record_issue_failure,
        failure_details=failure_details,
        log_failure=log_failure,
    )
