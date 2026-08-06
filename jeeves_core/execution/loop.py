from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Literal, cast

from jeeves_core.core.budgets import BudgetDecision, accumulated_usage, evaluate_budgets
from jeeves_core.core.config import ISSUE_SOURCE_POLL_SECONDS, Config
from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.core.git_refs import resolve_git_commit
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    PlannedTaskObserverEntry,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import (
    ImplementationReport,
    ReportParseError,
    ReportValidationError,
    ReviewReport,
    UsageTotals,
    format_report,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)
from jeeves_core.core.terminal import BOLD, MUTED, style
from jeeves_core.execution.acceptance_mcp import start_acceptance_mcp_runtime
from jeeves_core.execution.agent.types import AgentBackend, AgentRequest, AgentResult
from jeeves_core.execution.issue_work import IssueWorkContext, local_issue_work_context
from jeeves_core.execution.postconditions import (
    PostconditionResult,
    git_branch_exists,
    validate_implementation_postconditions,
    validate_review_postconditions,
)
from jeeves_core.execution.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)
from jeeves_core.execution.worktree import (
    WorktreeExecution,
    cleanup_worktree_execution,
    prepare_worktree_execution,
    pushd,
    read_existing_worktree_issue_file,
)
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    issue_provider_ref_from_mapping,
)
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockLease,
    IssueLockManager,
    IssueLockOwner,
)
from jeeves_core.issues.tracker import (
    AcceptanceCriterionRecord,
    CompletionPublication,
    IssueClaimResult,
    IssueLifecycle,
    IssueLifecycleError,
    IssueSection,
    IssueSelection,
    PlannedIssueEntry,
    acceptance_origin_for_provider_type,
    active_acceptance_criteria_items,
    bootstrap_acceptance_criteria_records,
    extract_issue_by_title,
    find_issue_section_by_heading_in_text,
    is_actionable_issue_section,
    issue_source_description,
    manifest_acceptance_criteria_records,
    parse_issue_sections,
    parse_issue_text,
    publish_local_issue_result,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError
from jeeves_core.providers.selection import (
    find_next_issue_with_lock,
    planned_issue_snapshot,
)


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


@dataclass(frozen=True)
class ResumeValidationError(Exception):
    classification: str
    detail: str

    def message(self) -> str:
        return f"{self.classification}: {self.detail}"


@dataclass(frozen=True)
class ResumePlan:
    issue_index: int
    iteration_number: int
    issue_file: Path
    issue_work_context: IssueWorkContext
    issue_heading: str
    issue_title: str
    issue_text: str
    issue_ref: IssueProviderRef | None
    source_url: str | None
    start_stage_index: int
    resume_state: StageState
    issue_lifecycle: IssueLifecycle
    post_review_action: PostReviewAction | None = None
    post_review_target_cycle: int | None = None


@dataclass(frozen=True)
class StageSpec:
    name: str
    prompt_builder: Callable[[Config, IssueWorkContext, str], str]
    expected_report_prefixes: tuple[str, ...]
    artifact_slug: str
    requires_issue_reload: bool
    report_parser: Callable[[str], object]
    report_validator: Callable[
        [object, str, str, str, Callable[[str], str | None]], None
    ]
    report_logger: Callable[[LogWriter, object], None]


StageState = Literal[
    "selected",
    "implementation_running",
    "implementation_done",
    "review_running",
    "review_done",
    "failed",
    "interrupted",
]

PostReviewAction = Literal[
    "advance_cycle",
    "publish_result",
    "complete_issue",
]

FINALIZATION_POST_REVIEW_ACTIONS = frozenset({"publish_result", "complete_issue"})


VALID_STAGE_TRANSITIONS: dict[StageState | None, frozenset[StageState]] = {
    None: frozenset({"selected"}),
    "selected": frozenset({"implementation_running", "failed", "interrupted"}),
    "implementation_running": frozenset(
        {"implementation_done", "failed", "interrupted"}
    ),
    "implementation_done": frozenset({"review_running", "failed", "interrupted"}),
    "review_running": frozenset({"review_done", "failed", "interrupted"}),
    "review_done": frozenset({"implementation_running", "failed", "interrupted"}),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


@dataclass
class IterationStateMachine:
    issue_title: str
    issue_heading: str
    issue_file: Path
    issue_work_context: IssueWorkContext
    original_issue_file: Path | None
    execution_issue_file: Path
    provider_name: str | None
    provider_issue_id: str | None
    provider_issue_ref: str | None
    source_label: str | None
    workfile_path: Path | None
    log: LogWriter
    manifest: RunManifest
    issue_index: int
    iteration_number: int
    observer: HarnessObserver
    state: StageState | None = None

    def transition(self, next_state: StageState, *, stage_name: str) -> None:
        allowed = VALID_STAGE_TRANSITIONS[self.state]
        if next_state not in allowed:
            raise RuntimeError(
                "internal harness error: invalid stage transition "
                f"from {self.state or '<start>'} to {next_state}"
            )

        timestamp = datetime.now(timezone.utc).isoformat()
        self.log.line(
            "State transition: "
            f"issue_title={self.issue_title!r} "
            f"issue_file={self.issue_file} "
            f"stage={stage_name} "
            f"timestamp={timestamp} "
            f"from={self.state or '<start>'} "
            f"to={next_state}"
        )
        self.state = next_state
        self.manifest.record_issue_state(self.issue_index, next_state)
        emit_observer_event(
            self.observer,
            HarnessEvent(
                event_type="issue_state_changed",
                timestamp=timestamp,
                run_id=self.manifest.run_id,
                iteration_number=self.iteration_number,
                issue_file=self.issue_file,
                issue_work_context=self.issue_work_context,
                original_issue_file=self.original_issue_file,
                execution_issue_file=self.execution_issue_file,
                issue_title=self.issue_title,
                issue_heading=self.issue_heading,
                provider_name=self.provider_name,
                provider_issue_id=self.provider_issue_id,
                provider_issue_ref=self.provider_issue_ref,
                source_label=self.source_label,
                workfile_path=self.workfile_path,
                stage_name=stage_name,
                status=next_state,
                artifact_paths=(self.manifest.path, self.manifest.timeline_path),
            ),
        )


def _string_issue_entry_field(
    issue_entry: dict[str, object], field_name: str
) -> str | None:
    value = issue_entry.get(field_name)
    return value if isinstance(value, str) and value else None


def _path_issue_entry_field(
    manifest: RunManifest, issue_entry: dict[str, object], field_name: str
) -> Path | None:
    value = issue_entry.get(field_name)
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return manifest.artifact_dir / path


def _observer_issue_metadata(
    manifest: RunManifest, issue_index: int
) -> dict[str, str | Path | None]:
    issue_entry = manifest.selected_issues[issue_index]
    return {
        "provider_name": _string_issue_entry_field(issue_entry, "provider_name"),
        "provider_issue_id": _string_issue_entry_field(
            issue_entry, "provider_issue_id"
        ),
        "provider_issue_ref": _string_issue_entry_field(
            issue_entry, "provider_issue_ref"
        ),
        "source_label": _string_issue_entry_field(issue_entry, "source_label"),
        "workfile_path": _path_issue_entry_field(
            manifest, issue_entry, "workfile_path"
        ),
    }


def _build_implementation_stage_prompt(
    config: Config, issue_work_context: IssueWorkContext, issue_text: str
) -> str:
    return build_prompt(config.runtime.instruction_text, issue_work_context, issue_text)


def _build_review_stage_prompt(
    config: Config, issue_work_context: IssueWorkContext, issue_text: str
) -> str:
    del config
    return build_review_prompt(issue_work_context, issue_text)


def _validate_implementation_stage_report(
    report: object,
    issue_title: str,
    branch: str,
    commit: str,
    resolve_commit: Callable[[str], str | None],
) -> None:
    implementation_report = cast(ImplementationReport, report)
    validate_implementation_report(
        implementation_report,
        issue_title=issue_title,
        branch=branch,
        commit=commit,
        resolve_commit=resolve_commit,
    )


def _validate_review_stage_report(
    report: object,
    issue_title: str,
    branch: str,
    commit: str,
    resolve_commit: Callable[[str], str | None],
) -> None:
    del branch
    review_report = cast(ReviewReport, report)
    validate_review_report(
        review_report,
        issue_title=issue_title,
        commit=commit,
        resolve_commit=resolve_commit,
    )


def _log_implementation_stage_report(log: LogWriter, report: object) -> None:
    implementation_report = cast(ImplementationReport, report)
    log.line(f"Implementation issue title: {implementation_report.issue_title}")
    log.line(f"Implementation branch: {implementation_report.branch}")
    log.line(f"Implementation commit: {implementation_report.commit}")
    log.line(f"Implementation quality gates: {implementation_report.quality_gates}")
    log.line(f"Implementation assumptions: {implementation_report.assumptions}")
    log.line(f"Implementation follow-up: {implementation_report.follow_up}")


def _log_review_stage_report(log: LogWriter, report: object) -> None:
    review_report = cast(ReviewReport, report)
    log.line(f"Review issue title: {review_report.issue_title}")
    log.line(f"Review commit: {review_report.reviewed_commit}")
    log.line(f"Review findings: {review_report.findings}")
    log.line(f"Review notes: {review_report.review_notes}")


def log_postcondition_result(log: LogWriter, result: PostconditionResult) -> None:
    log.line(
        "Postcondition validation: "
        f"stage={result.stage} status={result.status} "
        f"category={result.category} message={result.message}"
    )


def record_postcondition_results(
    manifest: RunManifest,
    issue_index: int,
    results: list[PostconditionResult],
) -> None:
    for result in results:
        manifest.record_postcondition_result(
            issue_index,
            stage_name=result.stage,
            status=result.status,
            category=result.category,
            message=result.message,
        )


def validate_stage_postconditions(
    *,
    spec: StageSpec,
    parsed_report: object,
    issue_file: Path,
    issue_heading: str,
    issue_text: str,
    manifest: RunManifest,
    issue_index: int,
) -> list[PostconditionResult]:
    if spec.name == "implementation":
        return validate_implementation_postconditions(
            cast(ImplementationReport, parsed_report),
            repository_root=manifest.execution_cwd,
            issue_file=issue_file,
            issue_heading=issue_heading,
            original_issue_text=issue_text,
            current_branch=cast(
                str,
                _invoke_git_reader(current_git_branch, manifest.execution_cwd),
            ),
            head_commit=cast(
                str,
                _invoke_git_reader(current_git_commit, manifest.execution_cwd),
            ),
        )

    if spec.name == "review":
        issue_entry = manifest.selected_issues[issue_index]
        implementation_commit = issue_entry.get("implementation_commit")
        return validate_review_postconditions(
            cast(ReviewReport, parsed_report),
            repository_root=manifest.execution_cwd,
            implementation_commit=(
                implementation_commit
                if isinstance(implementation_commit, str)
                else None
            ),
        )

    return []


def stage_specs() -> tuple[StageSpec, ...]:
    return (
        StageSpec(
            name="implementation",
            prompt_builder=_build_implementation_stage_prompt,
            expected_report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
            artifact_slug="implement",
            requires_issue_reload=False,
            report_parser=parse_implementation_report,
            report_validator=_validate_implementation_stage_report,
            report_logger=_log_implementation_stage_report,
        ),
        StageSpec(
            name="review",
            prompt_builder=_build_review_stage_prompt,
            expected_report_prefixes=REVIEW_REPORT_PREFIXES,
            artifact_slug="review",
            requires_issue_reload=True,
            report_parser=parse_review_report,
            report_validator=_validate_review_stage_report,
            report_logger=_log_review_stage_report,
        ),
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
            teardown_caused=_teardown_interrupt_requested(
                interruption_is_teardown_caused
            ),
        ) from exc


def _teardown_interrupt_requested(
    interruption_is_teardown_caused: Callable[[], bool] | None,
) -> bool:
    return bool(
        interruption_is_teardown_caused is not None
        and interruption_is_teardown_caused()
    )


def build_stage_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    stage: str,
    suffix: str,
    *,
    attempt_number: int = 1,
) -> Path:
    name = f"iteration-{iteration_number:03d}-{stage}"
    if attempt_number > 1:
        name += f"-attempt-{attempt_number:02d}"
    return tmp_dir / f"{name}.{suffix}"


def build_quality_gate_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    gate_index: int,
    suffix: str,
) -> Path:
    return (
        tmp_dir
        / f"iteration-{iteration_number:03d}-quality-gate-{gate_index:02d}.{suffix}"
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
                if _teardown_interrupt_requested(interruption_is_teardown_caused):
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


def current_git_branch(cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return result.stdout.strip()


def current_git_commit(cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return result.stdout.strip()


def current_git_repository_root(cwd: Path | None = None) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return Path(result.stdout.strip()).resolve()


def issue_lock_manager(repository_root: Path) -> IssueLockManager:
    return IssueLockManager(repository_root / ".jeeves-locks")


def issue_lock_owner(manifest: RunManifest) -> IssueLockOwner:
    return IssueLockOwner.for_run(
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )


PLANNED_TASK_PREVIEW_LIMIT: int | None = None


def emit_planned_snapshot_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    snapshot: tuple[PlannedIssueEntry, ...],
) -> None:
    planned_tasks = planned_task_observer_entries(snapshot, manifest=manifest)
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="planned_task_snapshot_available",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="available",
            artifact_paths=(manifest.path, manifest.timeline_path),
            planned_tasks=tuple(planned_tasks),
        ),
    )


def current_planned_snapshot(
    *,
    config: Config,
    lock_manager: IssueLockManager,
    lock_owner: IssueLockOwner,
    repository_root: Path,
) -> tuple[PlannedIssueEntry, ...]:
    return planned_issue_snapshot(
        config.issue_source,
        limit=PLANNED_TASK_PREVIEW_LIMIT,
        lock_manager=lock_manager,
        owner=lock_owner,
        include_issue=worktree_issue_actionable_filter(
            config=config,
            repository_root=repository_root,
        ),
    )


def worktree_issue_actionable_filter(
    *, config: Config, repository_root: Path
) -> Callable[[Path, IssueSection], bool] | None:
    if config.runtime.worktree.root_dir is None:
        return None

    def include_issue(issue_file: Path, section: IssueSection) -> bool:
        worktree_text = read_existing_worktree_issue_file(
            worktree_config=config.runtime.worktree,
            repository_root=repository_root,
            issue_file=issue_file,
            issue_heading=section.title,
        )
        if worktree_text is None:
            return True
        worktree_section = find_issue_section_by_heading_in_text(
            worktree_text, section.title
        )
        if worktree_section is None:
            return True
        return is_actionable_issue_section(worktree_section)

    return include_issue


def find_next_issue_for_execution(
    config: Config,
    *,
    lock_manager: IssueLockManager,
    lock_owner: IssueLockOwner,
    repository_root: Path,
) -> IssueSelection | None:
    return find_next_issue_with_lock(
        config.issue_source,
        lock_manager=lock_manager,
        owner=lock_owner,
        include_issue=worktree_issue_actionable_filter(
            config=config,
            repository_root=repository_root,
        ),
    )


def claim_issue_for_execution(
    selection: IssueSelection,
) -> IssueClaimResult:
    return selection.lifecycle.claim()


def complete_issue_after_review(selection: IssueSelection) -> None:
    selection.lifecycle.complete()


def planned_task_observer_entries(
    snapshot: tuple[PlannedIssueEntry, ...],
    *,
    manifest: RunManifest | None = None,
) -> tuple[PlannedTaskObserverEntry, ...]:
    planned_tasks: list[PlannedTaskObserverEntry] = []
    for entry in snapshot:
        manifest_issue_entry = _manifest_issue_entry_for_planned_task(manifest, entry)
        acceptance_issue_status: str | None = None
        acceptance_records: tuple[AcceptanceCriterionRecord, ...] = ()
        has_persisted_acceptance_state = False
        current_issue_cycle = None
        max_issue_cycles = None
        remaining_issue_cycles = None
        post_review_action = None
        post_review_target_cycle = None
        acceptance_items = entry.acceptance_criteria.items
        acceptance_completed = entry.acceptance_criteria.completed_count
        acceptance_total = entry.acceptance_criteria.total_count
        if isinstance(manifest_issue_entry, dict):
            acceptance_issue_status = (
                cast(str, manifest_issue_entry.get("acceptance_issue_status"))
                if isinstance(manifest_issue_entry.get("acceptance_issue_status"), str)
                else None
            )
            acceptance_records = manifest_acceptance_criteria_records(
                manifest_issue_entry.get("acceptance_state"),
                compatibility_items=manifest_issue_entry.get(
                    "acceptance_criteria_items"
                ),
                issue_provider_type=(
                    cast(str, manifest_issue_entry.get("issue_provider_type"))
                    if isinstance(manifest_issue_entry.get("issue_provider_type"), str)
                    else None
                ),
                issue_status=acceptance_issue_status,
            )
            has_persisted_acceptance_state = isinstance(
                manifest_issue_entry.get("acceptance_state"), list
            )
            if has_persisted_acceptance_state or acceptance_records:
                acceptance_items = active_acceptance_criteria_items(acceptance_records)
                acceptance_completed = sum(
                    1 for item in acceptance_items if item.checked
                )
                acceptance_total = len(acceptance_items)
            current_issue_cycle = _manifest_issue_int(
                manifest_issue_entry, "current_issue_cycle"
            )
            max_issue_cycles = _manifest_issue_int(
                manifest_issue_entry, "max_issue_cycles"
            )
            remaining_issue_cycles = _manifest_issue_int(
                manifest_issue_entry, "remaining_issue_cycles"
            )
            post_review_action = (
                cast(str, manifest_issue_entry.get("post_review_action"))
                if isinstance(manifest_issue_entry.get("post_review_action"), str)
                else None
            )
            post_review_target_cycle = _manifest_issue_int(
                manifest_issue_entry, "post_review_target_cycle"
            )
        planned_tasks.append(
            PlannedTaskObserverEntry(
                issue_file=entry.issue_file,
                issue_title=entry.display_title,
                issue_heading=entry.heading,
                provider_name=getattr(entry, "provider_name", None),
                provider_issue_id=getattr(entry, "provider_issue_id", None),
                provider_issue_ref=getattr(entry, "provider_issue_ref", None),
                source_label=getattr(entry, "source_label", None),
                workfile_path=getattr(entry, "workfile_path", None),
                status=entry.status,
                source_order=entry.source_order,
                acceptance_completed=acceptance_completed,
                acceptance_total=acceptance_total,
                acceptance_criteria_items=acceptance_items,
                acceptance_records=acceptance_records,
                has_persisted_acceptance_state=has_persisted_acceptance_state,
                acceptance_issue_status=acceptance_issue_status,
                current_issue_cycle=current_issue_cycle,
                max_issue_cycles=max_issue_cycles,
                remaining_issue_cycles=remaining_issue_cycles,
                post_review_action=post_review_action,
                post_review_target_cycle=post_review_target_cycle,
            )
        )
    return tuple(planned_tasks)


def _manifest_issue_int(issue_entry: dict[str, object], field_name: str) -> int | None:
    value = issue_entry.get(field_name)
    return value if isinstance(value, int) else None


def _manifest_issue_path_candidates(
    manifest: RunManifest, issue_entry: dict[str, object]
) -> tuple[Path, ...]:
    artifact_dir = manifest.path.parent
    paths: list[Path] = []
    seen: set[Path] = set()
    for field_name in (
        "workfile_path",
        "original_issue_file",
        "issue_file",
        "execution_issue_file",
    ):
        raw_value = issue_entry.get(field_name)
        if not isinstance(raw_value, str) or not raw_value:
            continue
        path = Path(raw_value)
        resolved = path if path.is_absolute() else (artifact_dir / path).resolve()
        if resolved in seen:
            continue
        paths.append(resolved)
        seen.add(resolved)
    return tuple(paths)


def _manifest_issue_entry_for_planned_task(
    manifest: RunManifest | None, entry: PlannedIssueEntry
) -> dict[str, object] | None:
    if manifest is None:
        return None
    selected_issues = manifest.data.get("selected_issues")
    if not isinstance(selected_issues, list):
        return None
    entry_paths = {
        path.resolve()
        for path in (entry.issue_file, entry.workfile_path)
        if path is not None
    }
    for issue_entry in selected_issues:
        if not isinstance(issue_entry, dict):
            continue
        provider_issue_id = issue_entry.get("provider_issue_id")
        if (
            entry.provider_issue_id is not None
            and isinstance(provider_issue_id, str)
            and provider_issue_id == entry.provider_issue_id
        ):
            return issue_entry
        issue_heading = issue_entry.get("issue_heading")
        if isinstance(issue_heading, str) and issue_heading == entry.heading:
            issue_paths = set(_manifest_issue_path_candidates(manifest, issue_entry))
            if not entry_paths or entry_paths & issue_paths:
                return issue_entry
        issue_title = issue_entry.get("issue_title")
        if isinstance(issue_title, str) and issue_title == entry.display_title:
            issue_paths = set(_manifest_issue_path_candidates(manifest, issue_entry))
            if not entry_paths or entry_paths & issue_paths:
                return issue_entry
    return None


def emit_session_waiting_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    message: str,
    waiting_reason: str,
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="session_waiting",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="waiting",
            failure_category=waiting_reason,
            message=message,
            artifact_paths=(manifest.path, manifest.timeline_path),
        ),
    )


def issue_source_poll_error_message(config: Config, error: ProviderHttpError) -> str:
    provider_description = issue_source_description(config.issue_source)
    detail = provider_request_error_message(config, error)
    return f"jeeves: waiting for actionable issues in {provider_description} ({detail})"


def provider_request_error_message(config: Config, error: ProviderHttpError) -> str:
    if config.issue_source.github is not None:
        from jeeves_core.providers.github import github_provider_error_message

        return github_provider_error_message(error)
    elif config.issue_source.forgejo is not None:
        from jeeves_core.providers.forgejo import forgejo_provider_error_message

        return forgejo_provider_error_message(error)
    elif config.issue_source.jira is not None:
        from jeeves_core.providers.jira import jira_provider_error_message

        return jira_provider_error_message(error)
    return error.message


def wait_for_issue_source_poll(
    *,
    poll_seconds: float = ISSUE_SOURCE_POLL_SECONDS,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
) -> None:
    if _teardown_interrupt_requested(interruption_is_teardown_caused):
        raise InterruptedRunError(teardown_caused=True)
    try:
        time.sleep(poll_seconds)
    except KeyboardInterrupt as exc:
        raise InterruptedRunError(
            teardown_caused=_teardown_interrupt_requested(
                interruption_is_teardown_caused
            )
        ) from exc
    if _teardown_interrupt_requested(interruption_is_teardown_caused):
        raise InterruptedRunError(teardown_caused=True)


def emit_failure_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    iteration_number: int | None,
    issue_file: Path | None,
    issue_work_context: IssueWorkContext | None,
    issue_title: str | None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    stage_name: str | None,
    classification: str | None,
    message: str,
    artifact_paths: tuple[Path, ...] = (),
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="failure",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=issue_work_context,
            issue_title=issue_title,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path,
            stage_name=stage_name,
            status="failed",
            failure_category=classification,
            failure_message=message,
            artifact_paths=(manifest.path, manifest.timeline_path, *artifact_paths),
        ),
    )


def emit_interruption_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    iteration_number: int | None,
    issue_file: Path | None,
    issue_work_context: IssueWorkContext | None,
    issue_title: str | None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    stage_name: str | None,
    message: str,
    artifact_paths: tuple[Path, ...] = (),
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="interruption",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=issue_work_context,
            issue_title=issue_title,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path,
            stage_name=stage_name,
            status="interrupted",
            failure_category="interrupted",
            failure_message=message,
            artifact_paths=(manifest.path, manifest.timeline_path, *artifact_paths),
        ),
    )


def current_git_context(cwd: Path | None = None) -> tuple[str, str]:
    return cast(str, _invoke_git_reader(current_git_branch, cwd)), cast(
        str, _invoke_git_reader(current_git_commit, cwd)
    )


def read_current_git_context(cwd: Path | None = None) -> tuple[str, str]:
    if cwd is None:
        return current_git_context()
    try:
        return current_git_context(cwd)
    except TypeError:
        return current_git_context()


def _invoke_git_reader(
    reader: Callable[..., str | Path], cwd: Path | None
) -> str | Path:
    if cwd is None:
        return reader()
    try:
        return reader(cwd)
    except TypeError:
        return reader()


def resolve_repository_commit(repository_root: Path, commit: str) -> str | None:
    return resolve_git_commit(repository_root, commit)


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


def recorded_manifest_path(manifest: RunManifest, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return manifest.artifact_dir / path


def observer_issue_paths(
    manifest: RunManifest, issue_index: int, issue_file: Path
) -> tuple[Path | None, Path]:
    issue_entry = manifest.selected_issues[issue_index]
    original_issue_file = recorded_manifest_path(
        manifest, issue_entry.get("original_issue_file")
    )
    execution_issue_file = recorded_manifest_path(
        manifest, issue_entry.get("execution_issue_file")
    )
    return original_issue_file, execution_issue_file or issue_file


def stage_index_by_name(stage_name: str) -> int:
    for index, spec in enumerate(stage_specs()):
        if spec.name == stage_name:
            return index
    raise ResumeValidationError(
        "resume_unsupported_stage",
        f"manifest recorded unknown stage {stage_name!r}",
    )


def infer_resume_target(
    issue_entry: dict[str, object],
) -> tuple[StageState, int, PostReviewAction | None, int | None]:
    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing stage records",
        )
    if not stages:
        return "selected", 0, None, None

    last_stage = stages[-1]
    stage_name = last_stage.get("stage_name")
    stage_status = last_stage.get("status")
    if not isinstance(stage_name, str) or not isinstance(stage_status, str):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue has invalid stage metadata",
        )

    if stage_status == "failed":
        raise ResumeValidationError(
            "resume_failed_stage",
            "manifest last recorded stage failed and cannot be resumed safely",
        )

    if stage_name == "implementation":
        if stage_status == "completed":
            return "implementation_done", stage_index_by_name("review"), None, None
        return "selected", stage_index_by_name("implementation"), None, None

    if stage_name == "review":
        post_review_action = issue_entry.get("post_review_action")
        if not isinstance(post_review_action, str) or not post_review_action:
            post_review_action = None
        post_review_target_cycle = issue_entry.get("post_review_target_cycle")
        if isinstance(post_review_target_cycle, bool):
            post_review_target_cycle = int(post_review_target_cycle)
        elif isinstance(post_review_target_cycle, (int, float, str)):
            post_review_target_cycle = int(post_review_target_cycle)
        else:
            post_review_target_cycle = None
        if stage_status == "completed":
            if post_review_action in FINALIZATION_POST_REVIEW_ACTIONS:
                return (
                    "review_done",
                    stage_index_by_name("review"),
                    cast(PostReviewAction, post_review_action),
                    post_review_target_cycle,
                )
            if post_review_action == "advance_cycle":
                return (
                    "review_done",
                    stage_index_by_name("implementation"),
                    "advance_cycle",
                    post_review_target_cycle,
                )
            return "review_done", stage_index_by_name("implementation"), None, None
        return "implementation_done", stage_index_by_name("review"), None, None

    raise ResumeValidationError(
        "resume_unsupported_stage",
        f"manifest recorded unsupported stage {stage_name!r}",
    )


def infer_missing_post_review_intent(
    issue_entry: dict[str, object],
    *,
    open_acceptance_count: int,
    max_issue_cycles: int,
) -> tuple[PostReviewAction, int | None] | None:
    if issue_entry.get("current_state") != "review_done":
        return None
    post_review_action = issue_entry.get("post_review_action")
    if isinstance(post_review_action, str) and post_review_action:
        return None
    stages = issue_entry.get("stages")
    if not isinstance(stages, list) or not stages:
        return None
    last_stage = stages[-1]
    if (
        not isinstance(last_stage, dict)
        or last_stage.get("stage_name") != "review"
        or last_stage.get("status") != "completed"
    ):
        return None
    if open_acceptance_count == 0:
        return "publish_result", None

    current_cycle_value = issue_entry.get("current_issue_cycle", 1)
    if isinstance(current_cycle_value, (int, float, str)):
        current_cycle = int(current_cycle_value)
    else:
        current_cycle = 1
    last_review_cycle_value = last_stage.get("cycle_number", current_cycle)
    last_review_cycle = (
        int(last_review_cycle_value)
        if isinstance(last_review_cycle_value, (int, float, str))
        else current_cycle
    )
    target_cycle = (
        current_cycle if current_cycle > last_review_cycle else last_review_cycle + 1
    )
    if target_cycle > max_issue_cycles:
        return None
    return "advance_cycle", target_cycle


def review_done_gap_reached_issue_cycle_cap(
    issue_entry: dict[str, object],
    *,
    open_acceptance_count: int,
    max_issue_cycles: int,
) -> bool:
    if issue_entry.get("current_state") != "review_done" or open_acceptance_count <= 0:
        return False
    post_review_action = issue_entry.get("post_review_action")
    if isinstance(post_review_action, str) and post_review_action:
        return False
    stages = issue_entry.get("stages")
    if not isinstance(stages, list) or not stages:
        return False
    last_stage = stages[-1]
    if (
        not isinstance(last_stage, dict)
        or last_stage.get("stage_name") != "review"
        or last_stage.get("status") != "completed"
    ):
        return False
    current_cycle_value = issue_entry.get("current_issue_cycle", 1)
    if isinstance(current_cycle_value, (int, float, str)):
        current_cycle = int(current_cycle_value)
    else:
        current_cycle = 1
    last_review_cycle_value = last_stage.get("cycle_number", current_cycle)
    last_review_cycle = (
        int(last_review_cycle_value)
        if isinstance(last_review_cycle_value, (int, float, str))
        else current_cycle
    )
    effective_cycle = max(current_cycle, last_review_cycle)
    return effective_cycle >= max_issue_cycles


def validate_resume_plan(
    config: Config,
    manifest: RunManifest,
    *,
    sync_issue_file: bool = True,
) -> ResumePlan:
    if not manifest.selected_issues:
        raise ResumeValidationError(
            "resume_no_selected_issue",
            "manifest does not contain a selected issue to resume",
        )

    current_repository_root = cast(
        Path, _invoke_git_reader(current_git_repository_root, manifest.cwd)
    )
    if current_repository_root != manifest.repository_root.resolve():
        raise ResumeValidationError(
            "resume_repository_mismatch",
            "current repository root does not match manifest repository root",
        )

    recorded_quality_gates = manifest.data.get("quality_gate_config", [])
    if not isinstance(recorded_quality_gates, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest quality gate config is invalid",
        )
    if (
        tuple(str(item) for item in recorded_quality_gates)
        != config.runtime.quality_gates
    ):
        raise ResumeValidationError(
            "resume_config_mismatch",
            "configured quality gates do not match manifest quality gate config",
        )

    issue_entry = manifest.selected_issues[-1]
    if (
        "max_issue_cycles" in issue_entry
        and manifest.issue_max_cycles(len(manifest.selected_issues) - 1)
        != config.runtime.max_issue_cycles
    ):
        raise ResumeValidationError(
            "resume_config_mismatch",
            "configured max issue cycles do not match manifest selected issue budget",
        )
    issue_index = len(manifest.selected_issues) - 1
    post_review_action = manifest.issue_post_review_action(issue_index)
    post_review_target_cycle = manifest.issue_post_review_target_cycle(issue_index)
    current_state = issue_entry.get("current_state")
    open_acceptance_count = issue_open_acceptance_count(manifest, issue_index)
    max_issue_cycles = manifest.issue_max_cycles(issue_index)
    if current_state == "review_done" and post_review_action is None:
        inferred_intent = infer_missing_post_review_intent(
            issue_entry,
            open_acceptance_count=open_acceptance_count,
            max_issue_cycles=max_issue_cycles,
        )
        if inferred_intent is not None:
            post_review_action, post_review_target_cycle = inferred_intent
            manifest.record_post_review_action(
                issue_index,
                action=post_review_action,
                target_cycle=post_review_target_cycle,
            )
        elif review_done_gap_reached_issue_cycle_cap(
            issue_entry,
            open_acceptance_count=open_acceptance_count,
            max_issue_cycles=max_issue_cycles,
        ):
            cycle_number = manifest.issue_current_cycle(issue_index)
            failure_message = issue_cycle_exhaustion_message(
                issue_title=str(issue_entry.get("issue_title") or ""),
                cycle_number=cycle_number,
                max_issue_cycles=max_issue_cycles,
                open_count=open_acceptance_count,
            )
            record_issue_failure(
                manifest,
                issue_index,
                failure_category="issue_cycle_limit_reached",
                failure_message=failure_message,
            )
            manifest.record_issue_state(issue_index, "failed")
            raise ResumeValidationError("issue_cycle_limit_reached", failure_message)
    if (
        current_state == "review_done"
        and open_acceptance_count == 0
        and post_review_action not in FINALIZATION_POST_REVIEW_ACTIONS
    ):
        raise ResumeValidationError(
            "resume_not_needed",
            "manifest already reached completed review state",
        )

    issue_file_value = issue_entry.get("execution_issue_file") or issue_entry.get(
        "issue_file"
    )
    issue_title_value = issue_entry.get("issue_title")
    iteration_number_value = issue_entry.get("iteration_number")
    selected_branch = issue_entry.get("selected_branch")
    selected_commit = issue_entry.get("selected_commit")
    if not isinstance(issue_file_value, str) or not isinstance(issue_title_value, str):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing issue file or title",
        )
    if not isinstance(iteration_number_value, int):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing iteration number",
        )
    if not isinstance(selected_branch, str) or not isinstance(selected_commit, str):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing selected git state",
        )

    issue_file = manifest.artifact_dir.joinpath(issue_file_value)
    if not issue_file.is_absolute():
        issue_file = manifest.execution_cwd.joinpath(issue_file_value)
    issue_file = issue_file.resolve()

    original_issue_value = issue_entry.get("original_issue_file")
    original_issue_file: Path | None = None
    identity_issue_file = issue_file
    validation_issue_file = issue_file
    if isinstance(original_issue_value, str) and original_issue_value:
        configured_issue_files = [
            path.resolve() for path in config.issue_source.issue_files()
        ]
        original_issue_file = manifest.artifact_dir.joinpath(original_issue_value)
        if not original_issue_file.is_absolute():
            original_issue_file = manifest.cwd.joinpath(original_issue_value)
        original_issue_file = original_issue_file.resolve()
        if original_issue_file not in configured_issue_files:
            raise ResumeValidationError(
                "resume_issue_file_mismatch",
                "configured issue file does not match manifest selected issue file",
            )
        identity_issue_file = original_issue_file
        validation_issue_file = original_issue_file

    issue_id_value = issue_entry.get("issue_id")
    if not isinstance(issue_id_value, str) or not issue_id_value:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing issue identity metadata",
        )
    stored_issue_heading = issue_entry.get("issue_heading")
    issue_ref = issue_provider_ref_from_mapping(issue_entry.get("provider_ref"))
    source_url = issue_entry.get("source_url")
    issue_heading, resolved_issue_title = resolve_resume_issue_identity(
        validation_issue_file,
        issue_heading=stored_issue_heading,
        issue_title=issue_title_value,
        issue_ref=issue_ref,
    )
    if issue_id_value != issue_identity_key(
        identity_issue_file,
        resolved_issue_title,
        issue_ref=issue_ref,
    ):
        raise ResumeValidationError(
            "resume_issue_identity_mismatch",
            "manifest selected issue identity no longer matches configured issue file",
        )

    issue_provider_type_value = issue_entry.get("issue_provider_type")
    issue_source_ref_value = issue_entry.get("issue_source_ref")
    issue_provider_type = (
        issue_provider_type_value
        if isinstance(issue_provider_type_value, str) and issue_provider_type_value
        else "local"
    )
    remote_provider_backed = (
        issue_ref is not None
        and original_issue_file is None
        and issue_provider_type != "local"
    )
    issue_work_context = IssueWorkContext(
        provider_type=issue_provider_type,
        source_display_ref=(
            issue_source_ref_value
            if isinstance(issue_source_ref_value, str) and issue_source_ref_value
            else str(original_issue_file or issue_file)
        ),
        editable_workfile=issue_file,
        source_issue_file=(
            None if remote_provider_backed else original_issue_file or issue_file
        ),
        provider_ref=None if issue_ref is None else issue_ref.stable_key,
        mode="remote" if remote_provider_backed else "local",
    )

    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing stage records",
        )

    (
        resume_state,
        start_stage_index,
        inferred_post_review_action,
        inferred_post_review_target_cycle,
    ) = infer_resume_target(issue_entry)
    issue_lifecycle = IssueLifecycle()
    current_branch, current_commit = read_current_git_context(manifest.execution_cwd)

    if resume_state == "selected":
        if current_branch != selected_branch or current_commit != selected_commit:
            raise ResumeValidationError(
                "resume_git_state_mismatch",
                "current branch or commit no longer matches manifest selection state",
            )
    else:
        implementation_branch = issue_entry.get("implementation_branch")
        implementation_commit = issue_entry.get("implementation_commit")
        if not isinstance(implementation_branch, str) or not implementation_branch:
            raise ResumeValidationError(
                "resume_manifest_invalid",
                "manifest is missing implementation branch for review resume",
            )
        if not isinstance(implementation_commit, str) or not implementation_commit:
            raise ResumeValidationError(
                "resume_manifest_invalid",
                "manifest is missing implementation commit for review resume",
            )
        branch_matches = current_branch == implementation_branch
        detached_head_matches = not current_branch and git_branch_exists(
            current_repository_root, implementation_branch
        )
        if (not branch_matches and not detached_head_matches) or (
            current_commit != implementation_commit
        ):
            raise ResumeValidationError(
                "resume_git_state_mismatch",
                "current branch or commit no longer matches manifest "
                "implementation state",
            )

    if (
        sync_issue_file
        and resume_state == "selected"
        and not stages
        and issue_file != validation_issue_file
    ):
        sync_execution_issue_file(validation_issue_file, issue_file)

    if (
        sync_issue_file
        and issue_ref is not None
        and issue_file != validation_issue_file
        and not (resume_state == "selected" and not stages)
    ):
        sync_provider_backed_execution_issue_heading(
            execution_issue_file=issue_file,
            issue_heading=issue_heading,
            issue_title=issue_title_value,
            stored_issue_heading=stored_issue_heading,
            issue_ref=issue_ref,
        )

    issue_text_file = issue_file
    if resume_state == "selected" and not stages:
        issue_text_file = validation_issue_file
    issue_text = load_resume_issue_text(
        issue_text_file,
        issue_heading,
        issue_title=issue_title_value,
        stored_issue_heading=stored_issue_heading,
        issue_ref=issue_ref,
    )
    if remote_provider_backed and issue_ref is not None:
        issue_lifecycle = resume_provider_issue_lifecycle(
            config,
            issue_ref=issue_ref,
            resume_state=resume_state,
        )
    elif config.issue_source.publish_result_enabled:
        issue_lifecycle = configured_local_issue_lifecycle(
            config,
            issue_file=issue_file,
            issue_heading=issue_heading,
        )

    return ResumePlan(
        issue_index=len(manifest.selected_issues) - 1,
        iteration_number=iteration_number_value,
        issue_file=issue_file,
        issue_work_context=issue_work_context,
        issue_heading=issue_heading,
        issue_title=resolved_issue_title,
        issue_text=issue_text,
        issue_ref=issue_ref,
        source_url=source_url if isinstance(source_url, str) else None,
        start_stage_index=start_stage_index,
        resume_state=resume_state,
        issue_lifecycle=issue_lifecycle,
        post_review_action=inferred_post_review_action,
        post_review_target_cycle=inferred_post_review_target_cycle,
    )


def resume_provider_issue_lifecycle(
    config: Config,
    *,
    issue_ref: IssueProviderRef,
    resume_state: StageState,
) -> IssueLifecycle:
    if config.issue_source.github is not None:
        from jeeves_core.providers.github import (
            GitHubIssueProvider,
            github_provider_error_message,
        )
        from jeeves_core.providers.github import (
            IssueUnavailableError as GitHubIssueUnavailableError,
        )

        provider = GitHubIssueProvider(config.issue_source)
        try:
            github_issue = provider.get_issue(issue_ref)
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                github_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=github_issue.labels,
            claim_label=config.issue_source.github.claim_label,
            done_label=config.issue_source.github.done_label,
            claim=lambda: _resume_provider_claim(
                provider.claim,
                issue_ref,
                unavailable_error=GitHubIssueUnavailableError,
            ),
            complete=lambda: provider.complete(issue_ref),
            publish_result=lambda publication: provider.publish_result(
                issue_ref, publication
            ),
        )

    if config.issue_source.forgejo is not None:
        from jeeves_core.providers.forgejo import (
            ForgejoIssueProvider,
            forgejo_provider_error_message,
        )
        from jeeves_core.providers.forgejo import (
            IssueUnavailableError as ForgejoIssueUnavailableError,
        )

        forgejo_provider = ForgejoIssueProvider(config.issue_source)
        try:
            forgejo_issue = forgejo_provider.get_issue(issue_ref)
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                forgejo_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=forgejo_issue.labels,
            claim_label=config.issue_source.forgejo.claim_label,
            done_label=config.issue_source.forgejo.done_label,
            claim=lambda: _resume_provider_claim(
                forgejo_provider.claim,
                issue_ref,
                unavailable_error=ForgejoIssueUnavailableError,
            ),
            complete=lambda: forgejo_provider.complete(issue_ref),
            publish_result=lambda publication: forgejo_provider.publish_result(
                issue_ref, publication
            ),
        )

    if config.issue_source.jira is not None:
        from jeeves_core.providers.jira import (
            JiraIssueProvider,
            jira_provider_error_message,
        )

        try:
            jira_provider = JiraIssueProvider(config.issue_source)
            jira_issue = jira_provider.fetch_issue(issue_ref)
        except ValueError as error:
            raise ResumeValidationError("missing_credentials", str(error)) from error
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                jira_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=jira_issue.labels,
            claim_label=config.issue_source.jira.claim_label,
            done_label=config.issue_source.jira.done_label,
            claim=lambda: _resume_jira_provider_claim(jira_provider, issue_ref),
            complete=lambda: jira_provider.complete(issue_ref),
            publish_result=lambda publication: jira_provider.publish_result(
                issue_ref, publication
            ),
        )

    raise ResumeValidationError(
        "resume_manifest_invalid",
        "provider-backed manifest issue does not match configured issue source",
    )


def _resume_provider_claim(
    claim: Callable[[IssueProviderRef], None],
    issue_ref: IssueProviderRef,
    *,
    unavailable_error: type[IssueLifecycleError],
) -> IssueClaimResult:
    try:
        claim(issue_ref)
    except unavailable_error as error:
        return IssueClaimResult(status="unavailable", reason=error.message)
    return IssueClaimResult(status="claimed")


def _resume_jira_provider_claim(
    provider: object,
    issue_ref: IssueProviderRef,
) -> IssueClaimResult:
    try:
        cast(Any, provider).claim(issue_ref)
    except IssueLifecycleError as error:
        return IssueClaimResult(status="unavailable", reason=error.message)
    return IssueClaimResult(status="claimed")


def _validated_resume_provider_lifecycle(
    *,
    issue_ref: IssueProviderRef,
    resume_state: StageState,
    labels: tuple[str, ...],
    claim_label: str,
    done_label: str,
    claim: Callable[[], IssueClaimResult],
    complete: Callable[[], None],
    publish_result: Callable[[CompletionPublication], None],
) -> IssueLifecycle:
    if done_label in labels:
        raise ResumeValidationError(
            "resume_issue_done",
            "provider issue "
            f"{issue_ref.display_ref} is already marked done and cannot be resumed",
        )
    if resume_state == "selected":
        if claim_label not in labels:
            raise ResumeValidationError(
                "resume_issue_unclaimed",
                "provider issue "
                f"{issue_ref.display_ref} no longer has claim label {claim_label!r} "
                "owned by resumed run",
            )
        return IssueLifecycle(
            claim=lambda: IssueClaimResult(status="claimed"),
            complete=complete,
            publish_result=publish_result,
        )
    return IssueLifecycle(claim=claim, complete=complete, publish_result=publish_result)


def configured_local_issue_lifecycle(
    config: Config, *, issue_file: Path, issue_heading: str
) -> IssueLifecycle:
    if (
        not config.issue_source.is_local
        or not config.issue_source.publish_result_enabled
    ):
        return IssueLifecycle()
    return IssueLifecycle(
        publish_result=lambda publication: publish_local_issue_result(
            issue_file,
            issue_heading=issue_heading,
            publication=publication,
        )
    )


def _parsed_stage_report(
    manifest: RunManifest, issue_index: int, stage_name: str
) -> dict[str, object]:
    issue_entry = manifest.selected_issues[issue_index]
    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise RuntimeError("manifest issue stages missing for completion publication")
    for stage_entry in reversed(stages):
        if stage_entry.get("stage_name") != stage_name:
            continue
        if stage_entry.get("status") != "completed":
            continue
        parsed_report = stage_entry.get("parsed_report")
        if isinstance(parsed_report, dict):
            return cast(dict[str, object], parsed_report)
        break
    raise RuntimeError(f"manifest missing completed {stage_name} report")


def build_completion_publication(
    manifest: RunManifest, issue_index: int
) -> CompletionPublication:
    issue_entry = manifest.selected_issues[issue_index]
    implementation_report = _parsed_stage_report(
        manifest, issue_index, "implementation"
    )
    review_report = _parsed_stage_report(manifest, issue_index, "review")
    implementation_commit = issue_entry.get("implementation_commit")
    if not isinstance(implementation_commit, str) or not implementation_commit:
        implementation_commit = implementation_report.get("commit")
    if not isinstance(implementation_commit, str) or not implementation_commit:
        raise RuntimeError("manifest missing implementation commit for publication")

    def field_text(report: dict[str, object], field_name: str) -> str:
        value = report.get(field_name)
        return value if isinstance(value, str) and value else "none"

    return CompletionPublication(
        task_key=implementation_commit,
        implementation_commit=implementation_commit,
        quality_gates=field_text(implementation_report, "quality_gates"),
        assumptions=field_text(implementation_report, "assumptions"),
        follow_up=field_text(implementation_report, "follow_up"),
        review_findings=field_text(review_report, "findings"),
        review_notes=field_text(review_report, "review_notes"),
    )


def publish_issue_after_review(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    lifecycle: IssueLifecycle,
) -> None:
    if not config.issue_source.publish_result_enabled:
        return
    publication = build_completion_publication(manifest, issue_index)
    log.line(
        "Publishing completion result: "
        f"task_key={publication.task_key} issue_title={issue_title!r}"
    )
    lifecycle.publish_result(publication)


def finalize_issue_after_review(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    issue_file: Path,
    stage_issue_text: str,
    lifecycle: IssueLifecycle,
) -> None:
    action = manifest.issue_post_review_action(issue_index)
    if action not in FINALIZATION_POST_REVIEW_ACTIONS:
        action = "publish_result"
        manifest.record_post_review_action(issue_index, action=action)
    try:
        if action == "publish_result":
            publish_issue_after_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=issue_title,
                lifecycle=lifecycle,
            )
            manifest.record_post_review_action(issue_index, action="complete_issue")
        complete_issue_after_review(
            IssueSelection(
                issue_file=issue_file,
                text=stage_issue_text,
                lifecycle=lifecycle,
            )
        )
    except ProviderHttpError as error:
        log.line(
            "Provider result publication failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            provider_request_error_message(config, error),
            classification=error.classification,
            issue_title=issue_title,
            stage="review",
        )
    except IssueLifecycleError as error:
        log.line(
            "Provider finalization failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            error.message,
            classification=error.classification,
            issue_title=issue_title,
            stage="review",
        )
    except OSError as error:
        log.line(f"Local result publication failed: {error}")
        die(
            f"failed to publish completion result: {error}",
            classification="issue_publication_failed",
            issue_title=issue_title,
            stage="review",
        )
    manifest.clear_post_review_action(issue_index)


def resume_post_review_cycle(
    *,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    target_cycle: int | None,
) -> None:
    if manifest.issue_post_review_action(issue_index) != "advance_cycle":
        return
    current_cycle = manifest.issue_current_cycle(issue_index)
    if target_cycle is None:
        target_cycle = current_cycle + 1
    if current_cycle > target_cycle:
        raise RuntimeError(
            "manifest recorded post-review target cycle behind current cycle "
            f"for issue {issue_title!r}"
        )
    if current_cycle == target_cycle:
        return
    if current_cycle + 1 != target_cycle:
        raise RuntimeError(
            "manifest recorded invalid post-review target cycle "
            f"for issue {issue_title!r}"
        )
    manifest.advance_issue_cycle(issue_index)


def resolve_resume_issue_identity(
    issue_file: Path,
    *,
    issue_heading: object,
    issue_title: str,
    issue_ref: IssueProviderRef | None,
) -> tuple[str, str]:
    sections = parse_issue_sections(issue_file)
    if isinstance(issue_heading, str) and issue_heading:
        for section in sections:
            if section.title == issue_heading:
                return issue_heading_title(section.text)
    for section in sections:
        section_heading, section_title = issue_heading_title(section.text)
        if section_title == issue_title:
            return section_heading, section_title
    if issue_ref is None:
        raise ResumeValidationError(
            "resume_issue_title_mismatch",
            "manifest selected issue title no longer exists in configured issue file",
        )
    if isinstance(issue_heading, str) and issue_heading:
        heading_prefix = issue_heading.split(":", 1)[0].strip()
        prefix_matches = [
            section
            for section in sections
            if section.title.split(":", 1)[0].strip() == heading_prefix
        ]
        if len(prefix_matches) == 1:
            return issue_heading_title(prefix_matches[0].text)
    if len(sections) == 1:
        return issue_heading_title(sections[0].text)
    raise ResumeValidationError(
        "resume_issue_title_mismatch",
        "provider-backed manifest issue could not be resolved after title change",
    )


def issue_heading_title(issue_text: str) -> tuple[str, str]:
    issue_heading = issue_text.splitlines()[0]
    if ": " not in issue_heading:
        return issue_heading, issue_heading
    return issue_heading, issue_heading.split(": ", 1)[1]


def refresh_manifest_issue_acceptance_criteria(
    manifest: RunManifest,
    *,
    issue_index: int,
    issue_work_context: IssueWorkContext,
    issue_heading: str,
) -> None:
    issue_text = extract_issue_by_title(
        issue_work_context.editable_workfile, issue_heading
    )
    if issue_text is None:
        return
    parsed_issue = parse_issue_text(issue_text)
    manifest.record_issue_acceptance_criteria(
        issue_index,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )


def issue_open_acceptance_count(manifest: RunManifest, issue_index: int) -> int:
    return sum(
        1
        for item in active_acceptance_criteria_items(
            manifest.issue_acceptance_records(issue_index)
        )
        if not item.checked
    )


def issue_cycle_exhaustion_message(
    *, issue_title: str, cycle_number: int, max_issue_cycles: int, open_count: int
) -> str:
    return (
        "issue cycle cap reached with unresolved acceptance criteria: "
        f"issue={issue_title!r} cycle={cycle_number}/{max_issue_cycles} "
        f"open_criteria={open_count}"
    )


def sync_execution_issue_file(
    source_issue_file: Path, execution_issue_file: Path
) -> None:
    execution_issue_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_issue_file, execution_issue_file)


def sync_provider_backed_execution_issue_heading(
    *,
    execution_issue_file: Path,
    issue_heading: str,
    issue_title: str,
    stored_issue_heading: object,
    issue_ref: IssueProviderRef,
) -> None:
    execution_issue_heading, _resolved_issue_title = resolve_resume_issue_identity(
        execution_issue_file,
        issue_heading=stored_issue_heading,
        issue_title=issue_title,
        issue_ref=issue_ref,
    )
    if execution_issue_heading == issue_heading:
        return

    lines = execution_issue_file.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\n") != execution_issue_heading:
            continue
        lines[index] = issue_heading + ("\n" if line.endswith("\n") else "")
        execution_issue_file.write_text("".join(lines), encoding="utf-8")
        return

    raise ResumeValidationError(
        "resume_issue_title_mismatch",
        "manifest selected issue title no longer exists in execution issue file",
    )


def load_resume_issue_text(
    issue_file: Path,
    issue_heading: str,
    *,
    issue_title: str,
    stored_issue_heading: object,
    issue_ref: IssueProviderRef | None,
) -> str:
    issue_text = extract_issue_by_title(issue_file, issue_heading)
    if issue_text is None and issue_ref is not None:
        execution_issue_heading, _execution_issue_title = resolve_resume_issue_identity(
            issue_file,
            issue_heading=stored_issue_heading,
            issue_title=issue_title,
            issue_ref=issue_ref,
        )
        issue_text = extract_issue_by_title(issue_file, execution_issue_heading)
    if issue_text is None:
        raise ResumeValidationError(
            "resume_issue_title_mismatch",
            "manifest selected issue title no longer exists in execution issue file",
        )
    return issue_text


def load_stage_issue_text(
    spec: StageSpec, issue_work_context: IssueWorkContext, issue_heading: str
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


def running_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_running")


def completed_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_done")


def log_stage_interrupt(
    log: LogWriter, *, issue_heading: str, stage: str, output_file: Path | None = None
) -> None:
    message = f"Interrupted: stage={stage} issue={issue_heading}"
    if output_file is not None:
        message += f" output={output_file}"
    log.line(message)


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


def run_quality_gates(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    iteration_number: int,
    issue_title: str,
    issue_file: Path,
    manifest: RunManifest,
    issue_index: int,
    observer: HarnessObserver,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
) -> None:
    commands = config.runtime.quality_gates
    if not commands:
        return

    cycle_number = manifest.issue_current_cycle(issue_index)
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
    for gate_index, command in enumerate(
        commands[len(recorded_results) :], start=len(recorded_results) + 1
    ):
        stdout_path = build_quality_gate_artifact_path(
            tmp_dir, iteration_number, gate_index, "stdout"
        )
        stderr_path = build_quality_gate_artifact_path(
            tmp_dir, iteration_number, gate_index, "stderr"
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
            message = f"quality gate failed: {command} (exit {returncode})"
            details = failure_details(
                classification="validation_failed",
                message=message,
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


def run_quality_gates_stage(
    *,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    iteration_number: int,
    issue_heading: str,
    issue_title: str,
    issue_file: Path,
    manifest: RunManifest,
    issue_index: int,
    state_machine: IterationStateMachine,
    observer: HarnessObserver,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
) -> None:
    try:
        run_quality_gates(
            config=config,
            log=log,
            tmp_dir=tmp_dir,
            iteration_number=iteration_number,
            issue_title=issue_title,
            issue_file=issue_file,
            manifest=manifest,
            issue_index=issue_index,
            observer=observer,
            interruption_is_teardown_caused=interruption_is_teardown_caused,
        )
    except KeyboardInterrupt as exc:
        log_stage_interrupt(log, issue_heading=issue_heading, stage="quality_gates")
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
            issue_file=issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            message="interrupted during quality_gates",
        )
        raise InterruptedRunError(
            issue_heading=issue_heading,
            stage="quality_gates",
            teardown_caused=_teardown_interrupt_requested(
                interruption_is_teardown_caused
            ),
        ) from exc
    except InterruptedRunError:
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
            issue_file=issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            message="interrupted during quality_gates",
        )
        raise
    except JeevesExit as error:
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
            issue_file=issue_file,
            issue_work_context=state_machine.issue_work_context,
            issue_title=issue_title,
            stage_name="quality_gates",
            classification=error.details.classification,
            message=error.details.message,
            artifact_paths=error.details.artifact_paths,
        )
        raise
    except SystemExit:
        state_machine.transition("failed", stage_name="quality_gates")
        raise
    except Exception as error:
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
            issue_file=issue_file,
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
    iteration_number: int,
    issue_heading: str,
    issue_title: str,
    issue_file: Path,
    manifest: RunManifest,
    issue_index: int,
    state_machine: IterationStateMachine,
    observer: HarnessObserver,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
) -> None:
    run_quality_gates_stage(
        config=config,
        log=log,
        tmp_dir=tmp_dir,
        iteration_number=iteration_number,
        issue_heading=issue_heading,
        issue_title=issue_title,
        issue_file=issue_file,
        manifest=manifest,
        issue_index=issue_index,
        state_machine=state_machine,
        observer=observer,
        interruption_is_teardown_caused=interruption_is_teardown_caused,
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
) -> None:
    original_issue_file, execution_issue_file = observer_issue_paths(
        manifest, issue_index, issue_file
    )
    observer_issue_metadata = _observer_issue_metadata(manifest, issue_index)
    provider_name = cast(str | None, observer_issue_metadata["provider_name"])
    provider_issue_id = cast(str | None, observer_issue_metadata["provider_issue_id"])
    provider_issue_ref = cast(str | None, observer_issue_metadata["provider_issue_ref"])
    source_label = cast(str | None, observer_issue_metadata["source_label"])
    workfile_path = cast(Path | None, observer_issue_metadata["workfile_path"])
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
            f"{stage_label} reusing persisted backend result from attempt "
            f"{attempt_number}"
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
                    f"{spec.name} postcondition {failed_postcondition.category}: "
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


def run_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_text: str,
    manifest: RunManifest | None = None,
    issue_lock: IssueLockLease | None = None,
    issue_ref: IssueProviderRef | None = None,
    source_url: str | None = None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    observer: HarnessObserver | None = None,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    work_context: IssueWorkContext | None = None,
    issue_work_context: IssueWorkContext | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> bool:
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    if manifest is None:
        manifest = RunManifest(
            tmp_dir,
            cwd=Path.cwd(),
            execution_cwd=Path.cwd(),
            command_line_inputs=[],
        )
    selected_issue_work_context = issue_work_context or work_context
    if selected_issue_work_context is None:
        selected_issue_work_context = local_issue_work_context(issue_file)
    if selected_issue_work_context.selected_issue_text is not None:
        issue_text = selected_issue_work_context.selected_issue_text
    if issue_ref is None and isinstance(
        selected_issue_work_context.source_ref, IssueProviderRef
    ):
        issue_ref = selected_issue_work_context.source_ref
    if issue_ref is not None:
        provider_name = provider_name or issue_ref.provider_name
        provider_issue_id = provider_issue_id or issue_ref.stable_key
        provider_issue_ref = provider_issue_ref or issue_ref.display_ref
        source_label = source_label or issue_ref.display_ref
    issue_heading, selected_issue_title = issue_heading_title(issue_text)
    lifecycle = issue_lifecycle or IssueLifecycle()
    try:
        claim_result = claim_issue_for_execution(
            IssueSelection(issue_file=issue_file, text=issue_text, lifecycle=lifecycle)
        )
    except IssueLifecycleError as error:
        log.line(
            "Provider claim failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            error.message,
            classification=error.classification,
            issue_title=selected_issue_title,
            stage="selection",
        )
    if claim_result.status != "claimed":
        log.line(
            "Provider claim skipped issue: "
            f"issue_title={selected_issue_title!r} reason={claim_result.reason!r}"
        )
        if issue_lock is not None:
            issue_lock_manager(manifest.repository_root).release(issue_lock)
        return False
    worktree_execution = prepare_worktree_execution(
        worktree_config=config.runtime.worktree,
        original_cwd=manifest.cwd,
        repository_root=manifest.repository_root,
        issue_heading=issue_heading,
        base_ref=cast(str, _invoke_git_reader(current_git_commit, manifest.cwd)),
    )
    (
        selected_issue_work_context,
        recorded_original_issue_file,
    ) = resolve_issue_work_context(selected_issue_work_context, worktree_execution)
    issue_file = selected_issue_work_context.editable_workfile
    if issue_lifecycle is None:
        lifecycle = configured_local_issue_lifecycle(
            config,
            issue_file=issue_file,
            issue_heading=issue_heading,
        )
    if provider_name is not None and workfile_path is None:
        workfile_path = selected_issue_work_context.workfile_path
    if (
        selected_issue_work_context.mode == "remote"
        and selected_issue_work_context.selected_issue_text is not None
    ):
        selected_issue_work_context.editable_workfile.parent.mkdir(
            parents=True, exist_ok=True
        )
        selected_issue_work_context.editable_workfile.write_text(
            selected_issue_work_context.selected_issue_text,
            encoding="utf-8",
        )
    manifest.record_execution_context(
        execution_cwd=worktree_execution.execution_cwd,
        worktree_path=worktree_execution.worktree_path,
        worktree_branch=worktree_execution.branch,
        worktree_cleanup=worktree_execution.cleanup,
    )
    selected_branch = cast(
        str,
        _invoke_git_reader(current_git_branch, worktree_execution.execution_cwd),
    )
    selected_commit = cast(
        str,
        _invoke_git_reader(current_git_commit, worktree_execution.execution_cwd),
    )
    parsed_issue = parse_issue_text(issue_text)
    acceptance_records = bootstrap_acceptance_criteria_records(
        parsed_issue.acceptance_criteria_items,
        origin=acceptance_origin_for_provider_type(
            selected_issue_work_context.provider_type
        ),
        issue_status=parsed_issue.status,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        original_issue_file=recorded_original_issue_file,
        issue_provider_type=selected_issue_work_context.provider_type,
        issue_source_ref=selected_issue_work_context.source_display_ref,
        issue_title=selected_issue_title,
        issue_ref=issue_ref,
        source_url=source_url,
        issue_heading=issue_heading,
        provider_name=provider_name,
        provider_issue_id=provider_issue_id,
        provider_issue_ref=provider_issue_ref,
        source_label=source_label,
        workfile_path=workfile_path or issue_file,
        iteration_number=iteration_number,
        initial_state="selected",
        selected_branch=selected_branch,
        selected_commit=selected_commit,
        max_issue_cycles=config.runtime.max_issue_cycles,
        issue_lock=issue_lock,
        worktree_branch=worktree_execution.branch,
        worktree_path=worktree_execution.worktree_path,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_records=acceptance_records,
        acceptance_issue_status=parsed_issue.status,
    )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="issue_selected",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=selected_issue_work_context,
            original_issue_file=recorded_original_issue_file,
            execution_issue_file=issue_file,
            issue_title=selected_issue_title,
            issue_heading=issue_heading,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path or issue_file,
            status="selected",
            artifact_paths=(manifest.path, manifest.timeline_path),
        ),
    )
    iteration_completed = False
    with pushd(worktree_execution.execution_cwd):
        try:
            run_selected_iteration(
                config=config,
                log=log,
                tmp_dir=tmp_dir,
                backend=backend,
                iteration_number=iteration_number,
                issue_file=issue_file,
                issue_text=(
                    issue_text
                    if issue_file == selected_issue_work_context.source_issue_file
                    else load_stage_issue_text(
                        stage_specs()[0], selected_issue_work_context, issue_heading
                    )
                ),
                issue_heading=issue_heading,
                selected_issue_title=selected_issue_title,
                issue_work_context=selected_issue_work_context,
                manifest=manifest,
                issue_index=issue_index,
                start_stage_index=0,
                state_before_resume=None,
                observer=observer,
                interruption_is_teardown_caused=interruption_is_teardown_caused,
                issue_lifecycle=lifecycle,
                post_review_action=None,
                post_review_target_cycle=None,
            )
            iteration_completed = True
        finally:
            if iteration_completed:
                if issue_lock is not None:
                    issue_lock_manager(manifest.repository_root).release(issue_lock)
                cleanup_worktree_execution(worktree_execution)
    return True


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
) -> None:
    observer_issue_metadata = _observer_issue_metadata(manifest, issue_index)
    state_machine = IterationStateMachine(
        selected_issue_title,
        issue_heading,
        issue_file,
        issue_work_context,
        *observer_issue_paths(manifest, issue_index, issue_file),
        cast(str | None, observer_issue_metadata["provider_name"]),
        cast(str | None, observer_issue_metadata["provider_issue_id"]),
        cast(str | None, observer_issue_metadata["provider_issue_ref"]),
        cast(str | None, observer_issue_metadata["source_label"]),
        cast(Path | None, observer_issue_metadata["workfile_path"]),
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
            f"iteration={iteration_number} state={state_before_resume} "
            f"stage={resume_stage}"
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
                                interruption_is_teardown_caused=(
                                    interruption_is_teardown_caused
                                ),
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
                        log_stage_interrupt(
                            log, issue_heading=issue_heading, stage=spec.name
                        )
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
                            teardown_caused=_teardown_interrupt_requested(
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
                            failure_category=(
                                error.details.classification or "internal_error"
                            ),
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


def resume_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    manifest: RunManifest,
    observer: HarnessObserver | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> None:
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    plan = validate_resume_plan(config, manifest)
    run_selected_iteration(
        config=config,
        log=log,
        tmp_dir=tmp_dir,
        backend=backend,
        iteration_number=plan.iteration_number,
        issue_file=plan.issue_file,
        issue_work_context=plan.issue_work_context,
        issue_text=plan.issue_text,
        issue_heading=plan.issue_heading,
        selected_issue_title=plan.issue_title,
        manifest=manifest,
        issue_index=plan.issue_index,
        start_stage_index=plan.start_stage_index,
        state_before_resume=plan.resume_state,
        observer=observer,
        issue_lifecycle=(
            plan.issue_lifecycle if issue_lifecycle is None else issue_lifecycle
        ),
        post_review_action=plan.post_review_action,
        post_review_target_cycle=plan.post_review_target_cycle,
    )


def run_loop(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    manifest: RunManifest | None = None,
    resume_plan: ResumePlan | None = None,
    observer: HarnessObserver | None = None,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> int:
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    if manifest is None:
        manifest = RunManifest(
            tmp_dir,
            cwd=Path.cwd(),
            execution_cwd=Path.cwd(),
            command_line_inputs=[],
        )
    completed = manifest.completed_iterations
    lock_manager = issue_lock_manager(manifest.repository_root)
    lock_owner = issue_lock_owner(manifest)
    try:
        planned_snapshot = current_planned_snapshot(
            config=config,
            lock_manager=lock_manager,
            lock_owner=lock_owner,
            repository_root=manifest.repository_root,
        )
    except ProviderHttpError as error:
        planned_snapshot = ()
        waiting_message = issue_source_poll_error_message(config, error)
        print(waiting_message, file=sys.stderr)
        emit_session_waiting_event(
            observer=observer,
            manifest=manifest,
            message=waiting_message,
            waiting_reason=error.classification,
        )
    emit_planned_snapshot_event(
        observer=observer,
        manifest=manifest,
        snapshot=planned_snapshot,
    )

    if resume_plan is not None:
        resume_lock: IssueLockLease
        try:
            resume_lock = lock_manager.acquire(
                issue_file=resume_plan.issue_file,
                issue_title=resume_plan.issue_title,
                owner=lock_owner,
                issue_ref=resume_plan.issue_ref,
                source_url=resume_plan.source_url,
            )
        except IssueLockConflict as error:
            die(
                error.reason,
                classification="issue_locked",
                artifact_paths=(error.lock_path,),
            )
        resumed_completed = False
        try:
            with pushd(manifest.execution_cwd):
                run_selected_iteration(
                    config=config,
                    log=log,
                    tmp_dir=tmp_dir,
                    backend=backend,
                    iteration_number=resume_plan.iteration_number,
                    issue_file=resume_plan.issue_file,
                    issue_work_context=resume_plan.issue_work_context,
                    issue_text=resume_plan.issue_text,
                    issue_heading=resume_plan.issue_heading,
                    selected_issue_title=resume_plan.issue_title,
                    manifest=manifest,
                    issue_index=resume_plan.issue_index,
                    start_stage_index=resume_plan.start_stage_index,
                    state_before_resume=resume_plan.resume_state,
                    observer=observer,
                    interruption_is_teardown_caused=interruption_is_teardown_caused,
                    issue_lifecycle=(
                        resume_plan.issue_lifecycle
                        if issue_lifecycle is None
                        else issue_lifecycle
                    ),
                    post_review_action=resume_plan.post_review_action,
                    post_review_target_cycle=resume_plan.post_review_target_cycle,
                )
            resumed_completed = True
        finally:
            if resumed_completed:
                lock_manager.release(resume_lock)
        completed += 1
        manifest.record_completed_iterations(completed)

    idle_message: str | None = None
    while True:
        if config.iterations is not None and completed >= config.iterations:
            waiting_reason = "iteration_limit_reached"
            waiting_message = "jeeves: waiting after completing configured iterations"
            if waiting_message != idle_message:
                print(waiting_message, file=sys.stderr)
                emit_session_waiting_event(
                    observer=observer,
                    manifest=manifest,
                    message=waiting_message,
                    waiting_reason=waiting_reason,
                )
                idle_message = waiting_message
            wait_for_issue_source_poll(
                interruption_is_teardown_caused=interruption_is_teardown_caused,
            )
            continue

        snapshot_failed = False
        try:
            latest_snapshot = current_planned_snapshot(
                config=config,
                lock_manager=lock_manager,
                lock_owner=lock_owner,
                repository_root=manifest.repository_root,
            )
        except ProviderHttpError as error:
            snapshot_failed = True
            waiting_reason = error.classification
            waiting_message = issue_source_poll_error_message(config, error)
        else:
            if latest_snapshot != planned_snapshot:
                planned_snapshot = latest_snapshot
                emit_planned_snapshot_event(
                    observer=observer,
                    manifest=manifest,
                    snapshot=planned_snapshot,
                )

        try:
            issue = None
            if not snapshot_failed:
                issue = find_next_issue_for_execution(
                    config,
                    lock_manager=lock_manager,
                    lock_owner=lock_owner,
                    repository_root=manifest.repository_root,
                )
            if snapshot_failed:
                pass
            else:
                waiting_reason = "no_actionable_issue"
                waiting_message = (
                    "jeeves: waiting for actionable issues in "
                    f"{issue_source_description(config.issue_source)}"
                )
        except ActionableIssueLocksError:
            issue = None
            waiting_reason = "issue_locked"
            waiting_message = (
                "jeeves: waiting for actionable issues in "
                f"{issue_source_description(config.issue_source)} "
                "(all actionable issues currently locked)"
            )
        except ProviderHttpError as error:
            issue = None
            waiting_reason = error.classification
            waiting_message = issue_source_poll_error_message(config, error)
        if issue is None:
            if waiting_message != idle_message:
                print(waiting_message, file=sys.stderr)
                emit_session_waiting_event(
                    observer=observer,
                    manifest=manifest,
                    message=waiting_message,
                    waiting_reason=waiting_reason,
                )
                idle_message = waiting_message
            wait_for_issue_source_poll(
                interruption_is_teardown_caused=interruption_is_teardown_caused,
            )
            continue

        if idle_message is not None:
            print(
                f"jeeves: resuming work on {issue_heading_title(issue.text)[0]}",
                file=sys.stderr,
            )
            idle_message = None

        iteration_ran = run_iteration(
            config,
            log,
            tmp_dir,
            backend,
            completed + 1,
            issue.issue_file,
            issue.text,
            manifest,
            issue.lock,
            issue.issue_ref,
            issue.source_url,
            issue.provider_name,
            issue.provider_issue_id,
            issue.provider_issue_ref,
            issue.source_label,
            issue.workfile_path,
            observer,
            interruption_is_teardown_caused,
            issue_work_context=issue.work_context,
            issue_lifecycle=issue.lifecycle,
        )
        if iteration_ran:
            completed += 1
            manifest.record_completed_iterations(completed)

    return completed
