from __future__ import annotations

import os
import re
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
from jeeves_core.core.errors import FailureDetails
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.persistence.stage_artifacts import StageArtifactStore

_SUMMARY_HEAD_BYTES = 32_768
_SUMMARY_TAIL_BYTES = 32_768
_SUMMARY_MAX_DIAGNOSTIC_LINES = 12
_SUMMARY_MAX_DIAGNOSTIC_CHARS = 2_000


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


def _quality_gate_summary_name(gate_index: int, suffix: str) -> str:
    return f"gate-{gate_index:02d}-summary.{suffix}"


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _read_output_sample(path: Path) -> tuple[str, bool]:
    size = _file_size(path)
    if size == 0:
        return "", False
    with path.open("rb") as handle:
        if size <= (_SUMMARY_HEAD_BYTES + _SUMMARY_TAIL_BYTES):
            return handle.read().decode("utf-8", errors="replace"), False
        head = handle.read(_SUMMARY_HEAD_BYTES)
        handle.seek(max(size - _SUMMARY_TAIL_BYTES, 0))
        tail = handle.read(_SUMMARY_TAIL_BYTES)
    text = head.decode("utf-8", errors="replace")
    text += "\n... truncated ...\n"
    text += tail.decode("utf-8", errors="replace")
    return text, True


def _interesting_diagnostic_lines(
    text: str, *, prefer_generic_tail: bool
) -> tuple[str, list[str]]:
    lines = [line.rstrip() for line in text.splitlines()]
    non_empty_lines = [line for line in lines if line.strip()]
    if not non_empty_lines:
        return "empty", []

    patterns: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
        (
            "pytest",
            (
                re.compile(r"^FAILED .*::.* - "),
                re.compile(r"^FAILED "),
                re.compile(r"^ERROR "),
                re.compile(r"^E\s+"),
                re.compile(r"AssertionError"),
                re.compile(r"^Traceback \(most recent call last\):$"),
                re.compile(r"^=+ FAILURES =+$"),
                re.compile(r"^=+ short test summary info =+$"),
            ),
        ),
        (
            "lint_or_typecheck",
            (
                re.compile(r"^[^\s].*:\d+(?::\d+)?:\s+(error|note|warning):", re.I),
                re.compile(r"^[^\s].*:\d+(?::\d+)?:\s+[A-Z]\d+\s+"),
                re.compile(r"^Found \d+ error"),
                re.compile(r"^error\[.*\]:"),
                re.compile(r"^\w\d{3} "),
            ),
        ),
        (
            "generic_failure",
            (
                re.compile(r"error", re.I),
                re.compile(r"exception", re.I),
                re.compile(r"failed", re.I),
            ),
        ),
    )

    for strategy, strategy_patterns in patterns:
        matches: list[str] = []
        for index, line in enumerate(non_empty_lines):
            if any(pattern.search(line) for pattern in strategy_patterns):
                if line not in matches:
                    matches.append(line)
                if (
                    index + 1 < len(non_empty_lines)
                    and non_empty_lines[index + 1] not in matches
                ):
                    matches.append(non_empty_lines[index + 1])
            if len(matches) >= _SUMMARY_MAX_DIAGNOSTIC_LINES:
                break
        if matches:
            return strategy, matches[:_SUMMARY_MAX_DIAGNOSTIC_LINES]

    tail_lines = non_empty_lines[-_SUMMARY_MAX_DIAGNOSTIC_LINES :]
    if prefer_generic_tail:
        return "generic_tail", tail_lines
    return "success_tail", tail_lines[:3]


def build_quality_gate_summary(
    *,
    command: str,
    status: str,
    exit_code: int,
    elapsed_seconds: float,
    stdout_path: Path,
    stderr_path: Path,
) -> dict[str, object]:
    stdout_text, stdout_truncated = _read_output_sample(stdout_path)
    stderr_text, stderr_truncated = _read_output_sample(stderr_path)
    prefer_generic_tail = status != "completed"
    strategy, excerpt_lines = _interesting_diagnostic_lines(
        "\n".join(part for part in (stderr_text, stdout_text) if part),
        prefer_generic_tail=prefer_generic_tail,
    )
    diagnostic_text = "\n".join(excerpt_lines)
    diagnostic_truncated = False
    if len(diagnostic_text) > _SUMMARY_MAX_DIAGNOSTIC_CHARS:
        truncated_text = diagnostic_text[: _SUMMARY_MAX_DIAGNOSTIC_CHARS].rstrip()
        excerpt_lines = truncated_text.splitlines()
        diagnostic_truncated = True
    return {
        "command": command,
        "status": status,
        "exit_code": exit_code,
        "elapsed_seconds": round(elapsed_seconds, 4),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "stdout_size_bytes": _file_size(stdout_path),
        "stderr_size_bytes": _file_size(stderr_path),
        "diagnostic_excerpt_strategy": strategy,
        "diagnostic_excerpt_lines": excerpt_lines,
        "diagnostic_excerpt_truncated": (
            diagnostic_truncated or stdout_truncated or stderr_truncated
        ),
        "stdout_sample_truncated": stdout_truncated,
        "stderr_sample_truncated": stderr_truncated,
    }


def render_quality_gate_summary_markdown(summary: dict[str, object]) -> str:
    excerpt_lines = summary.get("diagnostic_excerpt_lines")
    excerpt = excerpt_lines if isinstance(excerpt_lines, list) else []
    diagnostic_strategy = summary.get("diagnostic_excerpt_strategy")
    elapsed_value = summary.get("elapsed_seconds")
    elapsed_seconds = (
        float(elapsed_value) if isinstance(elapsed_value, int | float) else 0.0
    )
    stdout_path = summary.get("stdout_path")
    stderr_path = summary.get("stderr_path")
    stdout_size = summary.get("stdout_size_bytes")
    stderr_size = summary.get("stderr_size_bytes")
    excerpt_block = "- Diagnostic excerpt: none"
    if excerpt:
        excerpt_text = "\n".join(
            str(line) for line in excerpt if isinstance(line, str) and line.strip()
        )
        if excerpt_text:
            excerpt_block = "\n".join(
                [
                    f"- Diagnostic strategy: {diagnostic_strategy}",
                    "- Diagnostic excerpt:",
                    "```text",
                    excerpt_text,
                    "```",
                ]
            )
    notes: list[str] = []
    if summary.get("stdout_sample_truncated"):
        notes.append("stdout sampled with truncation")
    if summary.get("stderr_sample_truncated"):
        notes.append("stderr sampled with truncation")
    if summary.get("diagnostic_excerpt_truncated") and not notes:
        notes.append("diagnostic excerpt truncated")
    notes_text = "; ".join(notes) if notes else "none"
    return "\n".join(
        [
            "# Quality Gate Summary",
            "",
            f"- Command: `{summary.get('command')}`",
            f"- Status: {summary.get('status')}",
            f"- Exit code: {summary.get('exit_code')}",
            f"- Elapsed seconds: {elapsed_seconds:.2f}",
            f"- Stdout: {stdout_path} ({stdout_size} bytes)",
            f"- Stderr: {stderr_path} ({stderr_size} bytes)",
            f"- Notes: {notes_text}",
            "",
            excerpt_block,
            "",
        ]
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


def _quality_gate_feedback_text(
    *,
    command: str,
    returncode: int,
    elapsed_seconds: float,
    stdout_path: Path,
    stderr_path: Path,
    summary_json_path: Path,
    summary_markdown_path: Path,
) -> str:
    return "\n".join(
        [
            "# Quality Gate Feedback",
            "",
            f"- Command: `{command}`",
            f"- Exit code: {returncode}",
            f"- Elapsed seconds: {elapsed_seconds:.2f}",
            f"- Summary: {summary_markdown_path}",
            f"- Summary JSON: {summary_json_path}",
            f"- Stdout: {stdout_path}",
            f"- Stderr: {stderr_path}",
            "",
            "Read summary first. Inspect stdout/stderr only with targeted reads when "
            "summary is not enough. Fix implementation before rerunning quality gates.",
            "",
        ]
    )


def run_quality_gates(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    iteration_number: int,
    issue_title: str,
    manifest: RunManifest,
    issue_index: int,
    attempt_number: int | None = None,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    failure_details_fn: Callable[..., FailureDetails] | None = None,
    log_failure_fn: Callable[[LogWriter, FailureDetails], None] | None = None,
) -> bool:
    del failure_details_fn, log_failure_fn

    commands = config.runtime.quality_gates
    if not commands:
        commands = ()

    cycle_number = manifest.issue_current_cycle(issue_index)
    if attempt_number is None:
        attempt_number = manifest.stage_attempt_count(issue_index, "quality_gates") + 1
    quality_gate_store = StageArtifactStore.for_attempt(
        tmp_dir,
        iteration_number,
        "quality-gates",
        attempt_number=attempt_number,
    )
    stage_entry = manifest.latest_stage_entry_for_cycle(
        issue_index, "quality_gates", cycle_number
    )
    stage_started_here = not (
        isinstance(stage_entry, dict) and stage_entry.get("status") == "running"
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
    gate_failed = False
    if stage_started_here:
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
    elif (
        manifest.stage_artifact_path(issue_index, "quality_gates", "checkpoints")
        is None
    ):
        quality_gate_store.ensure_exists()
        checkpoints_path = quality_gate_store.write_text(
            "checkpoints.jsonl", "", atomic=True
        )
        manifest.record_stage_artifact(
            issue_index,
            stage_name="quality_gates",
            artifact_name="checkpoints",
            artifact_path=checkpoints_path,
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
        summary = build_quality_gate_summary(
            command=command,
            status=status,
            exit_code=returncode,
            elapsed_seconds=elapsed_seconds,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        summary_json_path = quality_gate_store.write_json(
            _quality_gate_summary_name(gate_index, "json"), summary, atomic=True
        )
        summary_markdown_path = quality_gate_store.write_text(
            _quality_gate_summary_name(gate_index, "md"),
            render_quality_gate_summary_markdown(summary),
            atomic=True,
        )
        manifest.record_quality_gate_result(
            issue_index,
            cycle_number=cycle_number,
            command=command,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            summary_json_path=summary_json_path,
            summary_markdown_path=summary_markdown_path,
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
            gate_failed = True
            feedback_path = quality_gate_store.write_text(
                "feedback.md",
                _quality_gate_feedback_text(
                    command=command,
                    returncode=returncode,
                    elapsed_seconds=elapsed_seconds,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                    summary_json_path=summary_json_path,
                    summary_markdown_path=summary_markdown_path,
                ),
                atomic=True,
            )
            manifest.record_stage_artifact(
                issue_index,
                stage_name="quality_gates",
                artifact_name="feedback",
                artifact_path=feedback_path,
            )
            log.line(
                "Quality gate failed; feedback recorded for implementation: "
                f"command={command!r} exit_code={returncode} "
                f"feedback={feedback_path}"
            )
            break
    if stage_started_here:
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
    return not gate_failed
