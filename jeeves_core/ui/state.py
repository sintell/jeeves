from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jeeves_core.core.observer import (
    AgentTodoItem,
    HarnessEvent,
    PlannedTaskObserverEntry,
)
from jeeves_core.core.reports import UsageTotals, extract_report_block
from jeeves_core.execution.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
)
from jeeves_core.issues.identity import normalized_issue_file
from jeeves_core.issues.tracker import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    active_acceptance_criteria_items,
    find_issue_section_by_heading,
    find_unique_issue_section_by_display_title,
    manifest_acceptance_criteria_records,
)

TaskStatus = str
StageStatus = str


def _copy_usage(usage: UsageTotals | None) -> UsageTotals | None:
    if usage is None:
        return None
    return UsageTotals(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        total_tokens=usage.total_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cache_read_tokens=usage.cache_read_tokens,
    )


def _sum_usage(usages: list[UsageTotals | None]) -> UsageTotals:
    total = UsageTotals()
    for usage in usages:
        if usage is None:
            continue
        total = total + usage
    return total


def _merge_paths(
    existing: tuple[Path, ...], incoming: tuple[Path, ...] | list[Path]
) -> tuple[Path, ...]:
    merged = list(existing)
    seen = {path for path in existing}
    for path in incoming:
        if path in seen:
            continue
        merged.append(path)
        seen.add(path)
    return tuple(merged)


def _merge_strings(
    existing: tuple[str, ...], incoming: tuple[str, ...] | list[str]
) -> tuple[str, ...]:
    merged = list(existing)
    seen = {value for value in existing}
    for value in incoming:
        if value in seen:
            continue
        merged.append(value)
        seen.add(value)
    return tuple(merged)


def _resolve_manifest_path(artifact_dir: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return artifact_dir / path


def _task_identity_key(
    issue_file: Path,
    *,
    provider_issue_id: str | None = None,
    issue_heading: str | None = None,
    issue_title: str | None = None,
) -> str:
    if provider_issue_id:
        return f"provider\0{provider_issue_id}"
    if issue_heading:
        suffix = f"heading\0{issue_heading}"
    elif issue_title:
        suffix = f"title\0{issue_title}"
    else:
        suffix = "file"
    return f"{normalized_issue_file(issue_file)}\0{suffix}"


def _task_identity_candidates(
    issue_files: tuple[Path, ...],
    *,
    provider_issue_id: str | None = None,
    issue_heading: str | None = None,
    issue_title: str | None = None,
) -> tuple[str, ...]:
    keys: list[str] = []
    if provider_issue_id:
        identity_issue_file = issue_files[0] if issue_files else Path(".")
        keys.append(
            _task_identity_key(
                identity_issue_file,
                provider_issue_id=provider_issue_id,
            )
        )
    keys.extend(
        _task_identity_key(
            issue_file,
            issue_heading=issue_heading,
            issue_title=issue_title,
        )
        for issue_file in issue_files
    )
    return tuple(dict.fromkeys(keys))


def _task_identity_keys_for_task(task: TuiTaskState) -> tuple[str, ...]:
    keys: list[str] = []
    if task.provider_issue_id:
        keys.append(
            _task_identity_key(
                task.issue_file,
                provider_issue_id=task.provider_issue_id,
            )
        )
    for issue_file in _merge_paths((task.issue_file,), task.issue_file_aliases):
        if task.issue_heading is not None:
            keys.append(
                _task_identity_key(
                    issue_file,
                    issue_heading=task.issue_heading,
                )
            )
        if task.issue_heading is None and task.issue_title:
            keys.append(_task_identity_key(issue_file, issue_title=task.issue_title))
        for issue_title in task.issue_title_aliases:
            keys.append(_task_identity_key(issue_file, issue_title=issue_title))
        if task.issue_heading is None and not task.issue_title:
            keys.append(_task_identity_key(issue_file))
    return tuple(dict.fromkeys(keys))


def _manifest_issue_file_candidates(
    artifact_dir: Path, issue_entry: dict[str, Any]
) -> tuple[Path, ...]:
    issue_files: tuple[Path, ...] = ()
    for field_name in (
        "workfile_path",
        "execution_issue_file",
        "original_issue_file",
        "issue_file",
    ):
        issue_file = _resolve_manifest_path(artifact_dir, issue_entry.get(field_name))
        if issue_file is None:
            continue
        issue_files = _merge_paths(issue_files, (issue_file,))
    return issue_files


def _usage_from_mapping(value: object) -> UsageTotals | None:
    if not isinstance(value, dict):
        return None
    return UsageTotals(
        input_tokens=int(value.get("input_tokens", 0) or 0),
        output_tokens=int(value.get("output_tokens", 0) or 0),
        reasoning_tokens=int(value.get("reasoning_tokens", 0) or 0),
        total_tokens=int(value.get("total_tokens", 0) or 0),
        cache_write_tokens=int(value.get("cache_write_tokens", 0) or 0),
        cache_read_tokens=int(value.get("cache_read_tokens", 0) or 0),
    )


def _issue_started_finished(status_history: object) -> tuple[str | None, str | None]:
    if not isinstance(status_history, list) or not status_history:
        return None, None
    first = status_history[0]
    last = status_history[-1]
    started_at = first.get("recorded_at") if isinstance(first, dict) else None
    finished_at = last.get("recorded_at") if isinstance(last, dict) else None
    return (
        started_at if isinstance(started_at, str) else None,
        finished_at if isinstance(finished_at, str) else None,
    )


def _task_status_for_issue_state(state: str | None) -> TaskStatus | None:
    if state in {None, "todo"}:
        return None
    if state in {
        "selected",
        "implementation_running",
        "implementation_done",
        "review_running",
    }:
        return "in_progress"
    if state == "review_done":
        return "completed"
    if state == "failed":
        return "failed"
    if state == "interrupted":
        return "interrupted"
    return state


def _acceptance_items_from_mapping_list(
    issue_entry: object,
) -> tuple[AcceptanceCriterionItem, ...]:
    if not isinstance(issue_entry, dict):
        return ()
    return active_acceptance_criteria_items(
        manifest_acceptance_criteria_records(
            issue_entry.get("acceptance_state"),
            compatibility_items=issue_entry.get("acceptance_criteria_items"),
            issue_provider_type=(
                issue_entry.get("issue_provider_type")
                if isinstance(issue_entry.get("issue_provider_type"), str)
                else None
            ),
            issue_status=(
                issue_entry.get("acceptance_issue_status")
                if isinstance(issue_entry.get("acceptance_issue_status"), str)
                else None
            ),
        )
    )


def _acceptance_records_from_mapping_list(
    issue_entry: object,
) -> tuple[AcceptanceCriterionRecord, ...]:
    if not isinstance(issue_entry, dict):
        return ()
    return manifest_acceptance_criteria_records(
        issue_entry.get("acceptance_state"),
        compatibility_items=issue_entry.get("acceptance_criteria_items"),
        issue_provider_type=(
            issue_entry.get("issue_provider_type")
            if isinstance(issue_entry.get("issue_provider_type"), str)
            else None
        ),
        issue_status=(
            issue_entry.get("acceptance_issue_status")
            if isinstance(issue_entry.get("acceptance_issue_status"), str)
            else None
        ),
    )


def _has_persisted_acceptance_state(issue_entry: object) -> bool:
    if not isinstance(issue_entry, dict):
        return False
    acceptance_state = issue_entry.get("acceptance_state")
    return isinstance(acceptance_state, list)


def _mapping_int(issue_entry: object, field_name: str) -> int | None:
    if not isinstance(issue_entry, dict):
        return None
    value = issue_entry.get(field_name)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return None


def _acceptance_counts(
    items: tuple[AcceptanceCriterionItem, ...],
) -> tuple[int, int]:
    return sum(1 for item in items if item.checked), len(items)


def _timeline_todos(value: object) -> tuple[AgentTodoItem, ...]:
    if not isinstance(value, list):
        return ()
    items: list[AgentTodoItem] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content:
            continue
        status = item.get("status")
        priority = item.get("priority")
        items.append(
            AgentTodoItem(
                content=content,
                status=status if isinstance(status, str) else None,
                priority=priority if isinstance(priority, str) else None,
            )
        )
    return tuple(items)


def _should_refresh_acceptance_for_issue_state(state: str | None) -> bool:
    return state in {"implementation_done", "review_done", "failed", "interrupted"}


@dataclass
class TuiStageState:
    stage_name: str
    status: StageStatus = "todo"
    artifact_paths: tuple[Path, ...] = ()
    elapsed_seconds: float | None = None
    previous_attempt_usage_totals: UsageTotals = field(default_factory=UsageTotals)
    token_usage: UsageTotals | None = None
    returncode: int | None = None
    final_report_present: bool | None = None
    failure_category: str | None = None
    failure_message: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


@dataclass
class TuiLogEntry:
    timestamp: str
    event_type: str
    message: str
    stage_name: str | None = None


@dataclass
class TuiTaskState:
    issue_file: Path
    issue_title: str
    source_order: int
    issue_heading: str | None = None
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None
    issue_file_aliases: tuple[Path, ...] = ()
    issue_title_aliases: tuple[str, ...] = ()
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...] = ()
    acceptance_records: tuple[AcceptanceCriterionRecord, ...] = ()
    has_persisted_acceptance_state: bool = False
    acceptance_issue_status: str | None = None
    acceptance_completed: int = 0
    acceptance_total: int = 0
    current_issue_cycle: int | None = None
    max_issue_cycles: int | None = None
    remaining_issue_cycles: int | None = None
    post_review_action: str | None = None
    post_review_target_cycle: int | None = None
    iteration_number: int | None = None
    status: TaskStatus = "todo"
    machine_state: str | None = None
    stages: list[TuiStageState] = field(default_factory=list)
    current_stage_name: str | None = None
    implementation_report_text: str | None = None
    review_report_text: str | None = None
    current_llm_response_text: str | None = None
    agent_todos: tuple[AgentTodoItem, ...] = ()
    progress_log: list[TuiLogEntry] = field(default_factory=list)
    usage_totals: UsageTotals = field(default_factory=UsageTotals)
    failure_category: str | None = None
    failure_message: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    last_updated_at: str | None = None

    @property
    def stable_key(self) -> str:
        return _task_identity_key(
            self.issue_file,
            provider_issue_id=self.provider_issue_id,
            issue_heading=self.issue_heading,
            issue_title=self.issue_title,
        )


@dataclass
class TuiSessionState:
    run_id: str | None = None
    manifest_path: Path | None = None
    status: str = "idle"
    status_message: str | None = None
    status_category: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    tasks: list[TuiTaskState] = field(default_factory=list)
    selected_task_index: int | None = None
    current_task_index: int | None = None
    current_stage_name: str | None = None
    run_usage_totals: UsageTotals = field(default_factory=UsageTotals)
    current_task_usage_totals: UsageTotals = field(default_factory=UsageTotals)


class TuiSessionStateStore:
    def __init__(self, *, max_live_messages: int = 200) -> None:
        self.max_live_messages = max_live_messages
        self.state = TuiSessionState()
        self._task_index_by_identity: dict[str, int] = {}
        self._task_index_by_file: dict[Path, int] = {}
        self._listeners: list[Callable[[], None]] = []
        self._selection_follows_current = True
        self._consumed_iterations = 0
        self._consumed_iterations_lock = threading.Lock()

    def consumed_iterations_snapshot(self) -> int:
        with self._consumed_iterations_lock:
            return self._consumed_iterations

    def add_listener(self, listener: Callable[[], None]) -> None:
        if listener in self._listeners:
            return
        self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[], None]) -> None:
        if listener not in self._listeners:
            return
        self._listeners.remove(listener)

    def notify_changed(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    def select_task_by_index(self, index: int) -> bool:
        if not self.state.tasks:
            return False
        bounded_index = max(0, min(index, len(self.state.tasks) - 1))
        changed = self.state.selected_task_index != bounded_index
        self.state.selected_task_index = bounded_index
        if changed:
            self._selection_follows_current = False
        if changed:
            self.notify_changed()
        return changed

    def select_next_task(self) -> bool:
        if not self.state.tasks:
            return False
        current_index = self.state.selected_task_index or 0
        return self.select_task_by_index(
            min(current_index + 1, len(self.state.tasks) - 1)
        )

    def select_previous_task(self) -> bool:
        if not self.state.tasks:
            return False
        current_index = self.state.selected_task_index or 0
        return self.select_task_by_index(max(current_index - 1, 0))

    def select_current_task(self) -> bool:
        current_index = self.state.current_task_index
        if current_index is None or not 0 <= current_index < len(self.state.tasks):
            return False

        changed = False
        if self.state.selected_task_index != current_index:
            self.state.selected_task_index = current_index
            changed = True
        if not self._selection_follows_current:
            self._selection_follows_current = True
            changed = True
        if changed:
            self.notify_changed()
        return changed

    def on_event(self, event: HarnessEvent) -> None:
        state_changed = False

        try:
            self._capture_manifest_path(event.artifact_paths)
            if event.run_id is not None:
                self.state.run_id = event.run_id
                state_changed = True

            if event.event_type == "session_started":
                self.state.status = event.status or "running"
                self.state.status_message = None
                self.state.status_category = None
                self.state.started_at = event.timestamp
                state_changed = True
                return
            if event.event_type == "session_waiting":
                self.state.status = event.status or "waiting"
                self.state.status_message = event.message
                self.state.status_category = event.failure_category
                self.state.finished_at = None
                self.state.current_stage_name = None
                state_changed = True
                return
            if event.event_type == "session_finished":
                self.state.status = event.status or "completed"
                self.state.status_message = event.message
                self.state.status_category = event.failure_category
                self.state.finished_at = event.timestamp
                state_changed = True
                return
            if event.event_type == "planned_task_snapshot_available":
                self._apply_planned_tasks(event.planned_tasks)
                if (
                    self.state.status == "waiting"
                    and self.state.current_task_index is None
                    and (event.planned_tasks or not event.artifact_paths)
                ):
                    self.state.status = event.status or "available"
                    self.state.status_message = None
                    self.state.status_category = None
                state_changed = True
                return
            if event.event_type == "issue_selected":
                task = self._ensure_task(event)
                self.state.status = "running"
                self.state.status_message = None
                self.state.status_category = None
                self.state.finished_at = None
                if event.iteration_number is not None:
                    task.iteration_number = event.iteration_number
                task.status = "in_progress"
                task.machine_state = event.status
                task.started_at = task.started_at or event.timestamp
                task.last_updated_at = event.timestamp
                self._set_current_task(task)
                self.state.current_stage_name = None
                self.state.current_task_usage_totals = UsageTotals()
                self._refresh_consumed_iterations()
                state_changed = True
                return
            if event.event_type == "issue_state_changed":
                task = self._ensure_task(event)
                if event.iteration_number is not None:
                    task.iteration_number = event.iteration_number
                task.machine_state = event.status
                mapped_status = _task_status_for_issue_state(event.status)
                if mapped_status is not None:
                    task.status = mapped_status
                if task.status == "in_progress":
                    task.failure_category = None
                    task.failure_message = None
                    task.finished_at = None
                task.last_updated_at = event.timestamp
                if task.status in {"completed", "failed", "interrupted"}:
                    task.finished_at = event.timestamp
                self._set_current_task(task)
                if (
                    task.status in {"failed", "interrupted", "completed"}
                    and event.stage_name is not None
                ):
                    stage = self._ensure_stage(task, event.stage_name)
                    if task.status == "completed" and stage.status == "in_progress":
                        stage.status = "completed"
                        stage.finished_at = event.timestamp
                    elif task.status in {"failed", "interrupted"}:
                        stage.status = task.status
                        stage.finished_at = event.timestamp
                if task.status in {"completed", "failed", "interrupted"}:
                    self.state.current_stage_name = None
                if _should_refresh_acceptance_for_issue_state(event.status):
                    self._refresh_task_acceptance_from_issue_file(
                        task,
                        issue_files=self._refresh_issue_files_for_event(event, task),
                    )
                self._refresh_usage_totals()
                self._refresh_consumed_iterations()
                state_changed = True
                return
            if event.event_type == "stage_started":
                stage_task = self._task_for_stage_event(event)
                if stage_task is None or event.stage_name is None:
                    return
                stage = self._ensure_stage(stage_task, event.stage_name)
                self._reset_stage_for_retry(
                    stage, preserve_backend_result=event.reused_backend_result is True
                )
                stage.status = "in_progress"
                stage.started_at = event.timestamp
                stage.artifact_paths = _merge_paths(
                    stage.artifact_paths, list(event.artifact_paths)
                )
                stage_task.current_stage_name = event.stage_name
                stage_task.last_updated_at = event.timestamp
                if (
                    event.reused_backend_result is True
                    and event.final_report_text is not None
                ):
                    self._capture_report_text(stage_task, event.final_report_text)
                self._set_current_task(stage_task)
                self.state.current_stage_name = event.stage_name
                state_changed = True
                return
            if event.event_type == "stage_finished":
                finished_task = self._task_for_stage_event(event)
                if finished_task is None or event.stage_name is None:
                    return
                stage = self._ensure_stage(finished_task, event.stage_name)
                stage.status = event.status or stage.status
                stage.finished_at = event.timestamp
                stage.artifact_paths = _merge_paths(
                    stage.artifact_paths, list(event.artifact_paths)
                )
                stage.failure_category = event.failure_category
                stage.failure_message = event.failure_message
                finished_task.failure_category = event.failure_category
                finished_task.failure_message = event.failure_message
                finished_task.last_updated_at = event.timestamp
                if stage.status == "completed" and event.stage_name in {
                    "implementation",
                    "review",
                }:
                    self._refresh_task_acceptance_from_issue_file(
                        finished_task,
                        issue_files=self._refresh_issue_files_for_event(
                            event, finished_task
                        ),
                    )
                if finished_task.current_stage_name == event.stage_name:
                    finished_task.current_stage_name = None
                if self.state.current_stage_name == event.stage_name:
                    self.state.current_stage_name = None
                self._refresh_usage_totals()
                self._refresh_consumed_iterations()
                state_changed = True
                return
            if event.event_type == "backend_completed":
                current_task = self._current_task()
                if current_task is None:
                    return
                current_task.last_updated_at = event.timestamp
                if current_task.current_stage_name is not None:
                    stage = self._ensure_stage(
                        current_task, current_task.current_stage_name
                    )
                    stage.returncode = event.returncode
                    stage.elapsed_seconds = event.elapsed_seconds
                    stage.final_report_present = event.final_report_present
                    if event.output_path is not None:
                        stage.artifact_paths = _merge_paths(
                            stage.artifact_paths, [event.output_path]
                        )
                    stage_usage = _copy_usage(event.total_usage)
                    if stage_usage is not None:
                        stage.token_usage = stage_usage
                self._refresh_usage_totals()
                state_changed = True
                return
            if event.event_type == "backend_tokens_updated":
                current_task = self._current_task()
                if current_task is None or current_task.current_stage_name is None:
                    return
                stage = self._ensure_stage(
                    current_task, current_task.current_stage_name
                )
                stage.token_usage = _copy_usage(event.total_usage or event.stage_usage)
                current_task.last_updated_at = event.timestamp
                self._refresh_usage_totals()
                state_changed = True
                return
            if event.event_type in {
                "backend_started",
                "backend_text",
                "backend_thought",
                "backend_tool_use",
                "backend_debug",
                "backend_step_started",
                "backend_step_finished",
            }:
                self._append_log_entry(event)
                state_changed = True
                return
            if event.event_type in {"failure", "interruption"}:
                failed_task = self._task_for_stage_event(event)
                if failed_task is None:
                    return
                failed_task.status = (
                    "failed" if event.event_type == "failure" else "interrupted"
                )
                failed_task.failure_category = event.failure_category
                failed_task.failure_message = event.failure_message
                failed_task.finished_at = event.timestamp
                failed_task.last_updated_at = event.timestamp
                if event.stage_name is not None:
                    stage = self._ensure_stage(failed_task, event.stage_name)
                    stage.status = failed_task.status
                    stage.finished_at = event.timestamp
                    stage.artifact_paths = _merge_paths(
                        stage.artifact_paths, list(event.artifact_paths)
                    )
                    stage.failure_category = event.failure_category
                    stage.failure_message = event.failure_message
                    if failed_task.current_stage_name == event.stage_name:
                        failed_task.current_stage_name = None
                self.state.current_stage_name = None
                self._refresh_usage_totals()
                self._refresh_consumed_iterations()
                state_changed = True
        finally:
            if state_changed:
                self.notify_changed()

    def hydrate_from_manifest(
        self,
        *,
        manifest_data: dict[str, Any],
        artifact_dir: Path,
    ) -> None:
        run_status = manifest_data.get("status")
        self.state.run_id = (
            manifest_data.get("run_id")
            if isinstance(manifest_data.get("run_id"), str)
            else None
        )
        self.state.manifest_path = (artifact_dir / "run-manifest.json").resolve()
        self.state.status = run_status if isinstance(run_status, str) else "idle"
        self.state.started_at = (
            manifest_data.get("started_at")
            if isinstance(manifest_data.get("started_at"), str)
            else None
        )
        self.state.finished_at = (
            manifest_data.get("finished_at")
            if isinstance(manifest_data.get("finished_at"), str)
            else None
        )

        selected_issues = manifest_data.get("selected_issues")
        tasks: list[TuiTaskState] = []
        if isinstance(selected_issues, list):
            for source_order, issue_entry in enumerate(selected_issues, start=1):
                if not isinstance(issue_entry, dict):
                    continue
                manifest_issue_file_candidates = _manifest_issue_file_candidates(
                    artifact_dir, issue_entry
                )
                issue_file_aliases = tuple(
                    path
                    for path in (
                        _resolve_manifest_path(
                            artifact_dir, issue_entry.get("workfile_path")
                        ),
                        _resolve_manifest_path(
                            artifact_dir, issue_entry.get("issue_file")
                        ),
                        _resolve_manifest_path(
                            artifact_dir, issue_entry.get("original_issue_file")
                        ),
                        _resolve_manifest_path(
                            artifact_dir, issue_entry.get("execution_issue_file")
                        ),
                    )
                    if path is not None
                )
                issue_file = _resolve_manifest_path(
                    artifact_dir,
                    issue_entry.get("original_issue_file")
                    or issue_entry.get("issue_file")
                    or issue_entry.get("execution_issue_file"),
                )
                if issue_file is None:
                    continue
                issue_title = issue_entry.get("issue_title")
                if not isinstance(issue_title, str) or not issue_title:
                    issue_title = issue_file.name
                current_state = issue_entry.get("current_state")
                if not isinstance(current_state, str):
                    current_state = None
                started_at, terminal_recorded_at = _issue_started_finished(
                    issue_entry.get("status_history")
                )
                acceptance_criteria_items = _acceptance_items_from_mapping_list(
                    issue_entry
                )
                acceptance_records = _acceptance_records_from_mapping_list(issue_entry)
                has_persisted_acceptance_state = _has_persisted_acceptance_state(
                    issue_entry
                )
                acceptance_completed, acceptance_total = _acceptance_counts(
                    acceptance_criteria_items
                )
                task = TuiTaskState(
                    issue_file=issue_file,
                    issue_title=issue_title,
                    issue_heading=(
                        issue_entry.get("issue_heading")
                        if isinstance(issue_entry.get("issue_heading"), str)
                        else None
                    ),
                    provider_name=(
                        issue_entry.get("provider_name")
                        if isinstance(issue_entry.get("provider_name"), str)
                        else None
                    ),
                    provider_issue_id=(
                        issue_entry.get("provider_issue_id")
                        if isinstance(issue_entry.get("provider_issue_id"), str)
                        else None
                    ),
                    provider_issue_ref=(
                        issue_entry.get("provider_issue_ref")
                        if isinstance(issue_entry.get("provider_issue_ref"), str)
                        else None
                    ),
                    source_label=(
                        issue_entry.get("source_label")
                        if isinstance(issue_entry.get("source_label"), str)
                        else None
                    ),
                    workfile_path=(
                        _resolve_manifest_path(
                            artifact_dir, issue_entry.get("workfile_path")
                        )
                        or _resolve_manifest_path(
                            artifact_dir, issue_entry.get("execution_issue_file")
                        )
                        or issue_file
                    ),
                    source_order=source_order,
                    issue_file_aliases=issue_file_aliases,
                    acceptance_criteria_items=acceptance_criteria_items,
                    acceptance_records=acceptance_records,
                    has_persisted_acceptance_state=has_persisted_acceptance_state,
                    acceptance_issue_status=(
                        issue_entry.get("acceptance_issue_status")
                        if isinstance(issue_entry.get("acceptance_issue_status"), str)
                        else None
                    ),
                    acceptance_completed=acceptance_completed,
                    acceptance_total=acceptance_total,
                    current_issue_cycle=_mapping_int(
                        issue_entry, "current_issue_cycle"
                    ),
                    max_issue_cycles=_mapping_int(issue_entry, "max_issue_cycles"),
                    remaining_issue_cycles=_mapping_int(
                        issue_entry, "remaining_issue_cycles"
                    ),
                    post_review_action=(
                        issue_entry.get("post_review_action")
                        if isinstance(issue_entry.get("post_review_action"), str)
                        else None
                    ),
                    post_review_target_cycle=_mapping_int(
                        issue_entry, "post_review_target_cycle"
                    ),
                    iteration_number=(
                        issue_entry.get("iteration_number")
                        if isinstance(issue_entry.get("iteration_number"), int)
                        else None
                    ),
                    status=_task_status_for_issue_state(current_state) or "todo",
                    machine_state=current_state,
                    failure_category=(
                        issue_entry.get("failure_category")
                        if isinstance(issue_entry.get("failure_category"), str)
                        else None
                    ),
                    failure_message=(
                        issue_entry.get("failure_message")
                        if isinstance(issue_entry.get("failure_message"), str)
                        else None
                    ),
                    started_at=started_at,
                    finished_at=(
                        terminal_recorded_at
                        if current_state in {"review_done", "failed", "interrupted"}
                        else None
                    ),
                    last_updated_at=terminal_recorded_at,
                )
                if (
                    not task.acceptance_criteria_items
                    and not has_persisted_acceptance_state
                    and task.status
                    in {
                        "in_progress",
                        "completed",
                    }
                ):
                    self._refresh_task_acceptance_from_issue_file(
                        task,
                        issue_files=manifest_issue_file_candidates,
                        overwrite_empty_only=True,
                    )
                stages = issue_entry.get("stages")
                if isinstance(stages, list):
                    for stage_entry in stages:
                        if not isinstance(stage_entry, dict):
                            continue
                        stage_name = stage_entry.get("stage_name")
                        if not isinstance(stage_name, str) or not stage_name:
                            continue
                        stage_status = stage_entry.get("status")
                        stage_elapsed = stage_entry.get("elapsed_time_seconds")
                        backend_return_code = stage_entry.get("backend_return_code")
                        artifact_paths = tuple(
                            path
                            for path in (
                                _resolve_manifest_path(
                                    artifact_dir,
                                    stage_entry.get("prompt_snapshot_path"),
                                ),
                                _resolve_manifest_path(
                                    artifact_dir,
                                    stage_entry.get("raw_output_path"),
                                ),
                            )
                            if path is not None
                        )
                        stage = TuiStageState(
                            stage_name=stage_name,
                            status=(
                                stage_status
                                if isinstance(stage_status, str)
                                else "todo"
                            ),
                            artifact_paths=artifact_paths,
                            elapsed_seconds=(
                                float(stage_elapsed)
                                if isinstance(stage_elapsed, (int, float))
                                else None
                            ),
                            token_usage=_usage_from_mapping(
                                stage_entry.get("token_usage")
                            ),
                            returncode=(
                                int(backend_return_code)
                                if isinstance(backend_return_code, int)
                                else None
                            ),
                            final_report_present=stage_entry.get("final_report_text")
                            is not None,
                            failure_category=(
                                stage_entry.get("failure_category")
                                if isinstance(stage_entry.get("failure_category"), str)
                                else None
                            ),
                            failure_message=(
                                stage_entry.get("failure_message")
                                if isinstance(stage_entry.get("failure_message"), str)
                                else None
                            ),
                        )
                        task.stages.append(stage)
                        final_report_text = stage_entry.get("final_report_text")
                        if isinstance(final_report_text, str):
                            self._capture_report_text(task, final_report_text)
                        if stage.status == "running":
                            task.current_stage_name = stage_name
                tasks.append(task)

        self.state.tasks = tasks
        self._hydrate_todos_from_timeline(
            manifest_data=manifest_data,
            artifact_dir=artifact_dir,
        )
        self._reindex_tasks()
        self.state.current_task_index = None
        for index, task in enumerate(self.state.tasks):
            if task.status == "in_progress":
                self.state.current_task_index = index
        if self.state.current_task_index is None and self.state.tasks:
            self.state.current_task_index = len(self.state.tasks) - 1
        self.state.selected_task_index = self.state.current_task_index
        self._selection_follows_current = True
        current_task = self._current_task()
        self.state.current_stage_name = (
            current_task.current_stage_name if current_task is not None else None
        )
        self._refresh_usage_totals()
        self._refresh_consumed_iterations()
        self.notify_changed()

    def _apply_planned_tasks(
        self, planned_tasks: tuple[PlannedTaskObserverEntry, ...]
    ) -> None:
        current_task_key = self._indexed_task_key(self.state.current_task_index)
        selected_task_key = self._indexed_task_key(self.state.selected_task_index)
        preserved_task_ids: set[int] = set()
        tasks: list[TuiTaskState] = []
        for entry in sorted(planned_tasks, key=lambda item: item.source_order):
            task = self._task_for_planned_entry(entry)
            if task is None:
                task = TuiTaskState(
                    issue_file=entry.issue_file,
                    issue_title=entry.issue_title,
                    issue_heading=entry.issue_heading,
                    provider_name=entry.provider_name,
                    provider_issue_id=entry.provider_issue_id,
                    provider_issue_ref=entry.provider_issue_ref,
                    source_label=entry.source_label,
                    workfile_path=entry.workfile_path or entry.issue_file,
                    source_order=entry.source_order,
                    issue_file_aliases=self._entry_issue_files(entry),
                )
            else:
                self._set_task_issue_file(task, entry.issue_file)
                self._register_task_aliases(task, self._entry_issue_files(entry))
            if task.issue_heading is None and entry.issue_heading is not None:
                self._register_task_title_alias(task, task.issue_title)
            task.issue_title = entry.issue_title
            if entry.issue_heading is not None:
                task.issue_heading = entry.issue_heading
            if entry.provider_name is not None:
                task.provider_name = entry.provider_name
            if entry.provider_issue_id is not None:
                task.provider_issue_id = entry.provider_issue_id
            if entry.provider_issue_ref is not None:
                task.provider_issue_ref = entry.provider_issue_ref
            if entry.source_label is not None:
                task.source_label = entry.source_label
            if entry.workfile_path is not None:
                task.workfile_path = entry.workfile_path
            task.source_order = entry.source_order
            task.acceptance_criteria_items = entry.acceptance_criteria_items
            task.acceptance_records = entry.acceptance_records
            task.has_persisted_acceptance_state = entry.has_persisted_acceptance_state
            task.acceptance_issue_status = entry.acceptance_issue_status
            task.acceptance_completed = entry.acceptance_completed
            task.acceptance_total = entry.acceptance_total
            task.current_issue_cycle = entry.current_issue_cycle
            task.max_issue_cycles = entry.max_issue_cycles
            task.remaining_issue_cycles = entry.remaining_issue_cycles
            task.post_review_action = entry.post_review_action
            task.post_review_target_cycle = entry.post_review_target_cycle
            if task.machine_state is None:
                task.status = "todo"
            tasks.append(task)
            preserved_task_ids.add(id(task))

        for task in self.state.tasks:
            if id(task) in preserved_task_ids:
                continue
            if task.status not in {"in_progress", "completed", "failed", "interrupted"}:
                continue
            tasks.append(task)

        self.state.tasks = tasks
        self._refresh_consumed_iterations()
        self._reindex_tasks(
            current_task_key=current_task_key,
            selected_task_key=selected_task_key,
        )
        if not self.state.tasks:
            self.state.selected_task_index = None
            self.state.current_task_index = None
            self._selection_follows_current = True
            return
        if (
            self.state.current_task_index is not None
            and self._selection_follows_current
        ):
            self.state.selected_task_index = self.state.current_task_index
            return
        if self.state.selected_task_index is None:
            self.state.selected_task_index = 0

    def _append_log_entry(self, event: HarnessEvent) -> None:
        task = self._current_task()
        if task is None:
            return
        message = self._log_message(event)
        if message is None:
            return
        task.last_updated_at = event.timestamp

        if event.event_type == "backend_text":
            task.current_llm_response_text = message
            self._capture_report_text(task, message)
            return

        if event.event_type == "backend_tool_use" and event.tool_name == "todowrite":
            task.agent_todos = event.agent_todos

        task.progress_log.append(
            TuiLogEntry(
                timestamp=event.timestamp,
                event_type=event.event_type,
                message=message,
                stage_name=task.current_stage_name,
            )
        )
        self._trim_progress_log(task)

    def _trim_progress_log(self, task: TuiTaskState) -> None:
        hidden_step_event_types = {"backend_step_started", "backend_step_finished"}
        visible_entry_indexes = [
            index
            for index, entry in enumerate(task.progress_log)
            if entry.event_type not in hidden_step_event_types
        ]
        indexes_to_remove: set[int] = set()

        overflow = len(visible_entry_indexes) - self.max_live_messages
        if overflow > 0:
            indexes_to_remove.update(visible_entry_indexes[:overflow])

        hidden_entry_indexes = [
            index
            for index, entry in enumerate(task.progress_log)
            if entry.event_type in hidden_step_event_types
        ]
        hidden_overflow = len(hidden_entry_indexes) - (self.max_live_messages * 2)
        if hidden_overflow > 0:
            indexes_to_remove.update(hidden_entry_indexes[:hidden_overflow])

        if not indexes_to_remove:
            return

        task.progress_log = [
            entry
            for index, entry in enumerate(task.progress_log)
            if index not in indexes_to_remove
        ]

    def _capture_report_text(self, task: TuiTaskState, message: str) -> None:
        implementation_report = extract_report_block(
            message, IMPLEMENTATION_REPORT_PREFIXES
        )
        if implementation_report is not None:
            task.implementation_report_text = implementation_report
        review_report = extract_report_block(message, REVIEW_REPORT_PREFIXES)
        if review_report is not None:
            task.review_report_text = review_report

    def _log_message(self, event: HarnessEvent) -> str | None:
        if event.event_type == "backend_started" and event.backend_url is not None:
            return f"Backend started: {event.backend_url}"
        if event.event_type == "backend_text":
            return event.message
        if event.event_type == "backend_thought":
            return event.message
        if event.event_type == "backend_tool_use":
            tool_name = event.tool_name or "unknown"
            title = event.tool_title or tool_name
            status = f" [{event.tool_status}]" if event.tool_status else ""
            return f"Tool: {title} ({tool_name}){status}"
        if event.event_type == "backend_debug":
            return event.message or event.raw_line
        if event.event_type == "backend_step_started":
            return "Step started"
        if event.event_type == "backend_step_finished":
            if event.step_reason is not None:
                return f"Step finished: {event.step_reason}"
            return "Step finished"
        return None

    def _task_for_stage_event(self, event: HarnessEvent) -> TuiTaskState | None:
        if self._event_issue_files(event) or event.provider_issue_id is not None:
            return self._ensure_task(event)
        return self._current_task()

    def _ensure_task(self, event: HarnessEvent) -> TuiTaskState:
        issue_files = self._event_issue_files(event)
        if not issue_files:
            current_task = self._current_task()
            if current_task is None:
                raise ValueError(
                    "event missing issue_file and no current task available"
                )
            return current_task

        preferred_issue_file = self._preferred_event_issue_file(event, issue_files)
        task = self._task_for_event(event, issue_files)
        if task is not None:
            self._register_task_aliases(task, issue_files)
            if preferred_issue_file is not None:
                self._set_task_issue_file(task, preferred_issue_file)
            if task.issue_heading is None and event.issue_heading is not None:
                self._register_task_title_alias(task, task.issue_title)
            if event.issue_title is not None:
                task.issue_title = event.issue_title
            if event.issue_heading is not None:
                task.issue_heading = event.issue_heading
            if event.provider_name is not None:
                task.provider_name = event.provider_name
            if event.provider_issue_id is not None:
                task.provider_issue_id = event.provider_issue_id
            if event.provider_issue_ref is not None:
                task.provider_issue_ref = event.provider_issue_ref
            if event.source_label is not None:
                task.source_label = event.source_label
            if event.workfile_path is not None:
                task.workfile_path = event.workfile_path
            self._reindex_tasks()
            return task

        source_order = len(self.state.tasks)
        issue_file = preferred_issue_file or issue_files[0]
        task = TuiTaskState(
            issue_file=issue_file,
            issue_title=event.issue_title or issue_file.name,
            issue_heading=event.issue_heading,
            provider_name=event.provider_name,
            provider_issue_id=event.provider_issue_id,
            provider_issue_ref=event.provider_issue_ref,
            source_label=event.source_label,
            workfile_path=event.workfile_path or issue_file,
            source_order=source_order,
            issue_file_aliases=issue_files,
        )
        self.state.tasks.append(task)
        self._reindex_tasks()
        return task

    def _event_issue_files(self, event: HarnessEvent) -> tuple[Path, ...]:
        issue_files: tuple[Path, ...] = ()
        for issue_file in (
            event.workfile_path,
            event.original_issue_file,
            event.issue_file,
            event.execution_issue_file,
        ):
            if issue_file is None:
                continue
            issue_files = _merge_paths(issue_files, (issue_file,))
        return issue_files

    def _preferred_event_issue_file(
        self, event: HarnessEvent, issue_files: tuple[Path, ...]
    ) -> Path | None:
        if event.original_issue_file is not None:
            return event.original_issue_file
        if event.issue_file is not None:
            return event.issue_file
        if event.execution_issue_file is not None:
            return event.execution_issue_file
        if issue_files:
            return issue_files[0]
        return None

    def _refresh_issue_files_for_event(
        self, event: HarnessEvent, task: TuiTaskState
    ) -> tuple[Path, ...]:
        issue_files: tuple[Path, ...] = ()
        for issue_file in (
            event.workfile_path,
            event.execution_issue_file,
            event.original_issue_file,
            event.issue_file,
        ):
            if issue_file is None:
                continue
            issue_files = _merge_paths(issue_files, (issue_file,))
        return _merge_paths(issue_files, self._task_issue_files(task))

    def _task_for_issue_file(self, issue_file: Path) -> TuiTaskState | None:
        task_index = self._task_index_by_file.get(issue_file)
        if task_index is None:
            return None
        return self.state.tasks[task_index]

    def _task_for_planned_entry(
        self, entry: PlannedTaskObserverEntry
    ) -> TuiTaskState | None:
        issue_files = self._entry_issue_files(entry)
        task = self._task_for_identity_candidates(
            issue_files,
            provider_issue_id=entry.provider_issue_id,
            issue_heading=entry.issue_heading,
            issue_title=entry.issue_title,
        )
        if task is not None:
            return task
        if entry.issue_title and entry.issue_heading is not None:
            task = self._task_for_heading_upgrade(
                issue_files, issue_title=entry.issue_title
            )
            if task is not None:
                return task
        if entry.issue_heading is None:
            return self._task_for_unique_issue_title(
                issue_files, issue_title=entry.issue_title
            )
        return None

    def _task_for_event(
        self, event: HarnessEvent, issue_files: tuple[Path, ...]
    ) -> TuiTaskState | None:
        task = self._task_for_identity_candidates(
            issue_files,
            provider_issue_id=event.provider_issue_id,
            issue_heading=event.issue_heading,
            issue_title=event.issue_title,
        )
        if task is not None:
            return task
        if event.issue_heading is not None and event.issue_title is not None:
            task = self._task_for_heading_upgrade(
                issue_files, issue_title=event.issue_title
            )
            if task is not None:
                return task
        if event.issue_heading is None and event.issue_title is not None:
            task = self._task_for_unique_issue_title(
                issue_files, issue_title=event.issue_title
            )
            if task is not None:
                return task
        if event.issue_heading is not None or event.issue_title is not None:
            return None
        for issue_file in issue_files:
            task = self._task_for_issue_file(issue_file)
            if task is not None:
                return task
        return None

    def _task_for_identity_candidates(
        self,
        issue_files: tuple[Path, ...],
        *,
        provider_issue_id: str | None = None,
        issue_heading: str | None = None,
        issue_title: str | None = None,
    ) -> TuiTaskState | None:
        for identity_key in _task_identity_candidates(
            issue_files,
            provider_issue_id=provider_issue_id,
            issue_heading=issue_heading,
            issue_title=issue_title,
        ):
            task_index = self._task_index_by_identity.get(identity_key)
            if task_index is None:
                continue
            return self.state.tasks[task_index]
        return None

    def _task_for_unique_issue_title(
        self, issue_files: tuple[Path, ...], *, issue_title: str
    ) -> TuiTaskState | None:
        matches: list[TuiTaskState] = []
        seen_task_ids: set[int] = set()
        for issue_file in issue_files:
            for task in self.state.tasks:
                if id(task) in seen_task_ids:
                    continue
                if issue_title != task.issue_title:
                    continue
                if issue_file not in self._task_issue_files(task):
                    continue
                matches.append(task)
                seen_task_ids.add(id(task))
        if len(matches) == 1:
            return matches[0]
        return None

    def _task_for_heading_upgrade(
        self, issue_files: tuple[Path, ...], *, issue_title: str
    ) -> TuiTaskState | None:
        task = self._task_for_unique_issue_title(issue_files, issue_title=issue_title)
        if task is None or task.issue_heading is not None:
            return None
        return task

    def _hydrate_todos_from_timeline(
        self, *, manifest_data: dict[str, Any], artifact_dir: Path
    ) -> None:
        timeline_path = _resolve_manifest_path(
            artifact_dir, manifest_data.get("timeline_path")
        ) or (artifact_dir / "event-timeline.jsonl")
        try:
            lines = timeline_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return

        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("event_type") != "tool_use":
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict) or payload.get("tool") != "todowrite":
                continue
            todos = _timeline_todos(payload.get("todos"))
            task = self._task_for_timeline_entry(entry)
            if task is None:
                continue
            task.agent_todos = todos

    def _task_for_timeline_entry(self, entry: dict[str, Any]) -> TuiTaskState | None:
        issue_title = entry.get("issue_title")
        iteration_number = entry.get("iteration_number")
        exact_matches = [
            task
            for task in self.state.tasks
            if (
                (not isinstance(issue_title, str) or task.issue_title == issue_title)
                and (
                    not isinstance(iteration_number, int)
                    or task.iteration_number == iteration_number
                )
            )
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        if isinstance(issue_title, str):
            title_matches = [
                task for task in self.state.tasks if task.issue_title == issue_title
            ]
            if len(title_matches) == 1:
                return title_matches[0]
        return None

    def _register_task_title_alias(
        self, task: TuiTaskState, issue_title: str | None
    ) -> None:
        if not issue_title:
            return
        task.issue_title_aliases = _merge_strings(
            task.issue_title_aliases, (issue_title,)
        )

    def _register_task_aliases(
        self, task: TuiTaskState, issue_files: tuple[Path, ...]
    ) -> None:
        task.issue_file_aliases = _merge_paths(
            self._task_issue_files(task), issue_files
        )

    def _set_task_issue_file(self, task: TuiTaskState, issue_file: Path) -> None:
        if task.issue_file == issue_file:
            self._register_task_aliases(task, (issue_file,))
            return
        task.issue_file_aliases = _merge_paths(
            self._task_issue_files(task), (issue_file,)
        )
        task.issue_file = issue_file

    def _task_issue_files(self, task: TuiTaskState) -> tuple[Path, ...]:
        issue_files = _merge_paths((task.issue_file,), task.issue_file_aliases)
        if task.workfile_path is not None:
            issue_files = _merge_paths(issue_files, (task.workfile_path,))
        return issue_files

    def _entry_issue_files(self, entry: PlannedTaskObserverEntry) -> tuple[Path, ...]:
        issue_files: tuple[Path, ...] = (entry.issue_file,)
        if entry.workfile_path is not None:
            issue_files = _merge_paths(issue_files, (entry.workfile_path,))
        return issue_files

    def _capture_manifest_path(self, artifact_paths: tuple[Path, ...]) -> None:
        for path in artifact_paths:
            if path.name != "run-manifest.json":
                continue
            self.state.manifest_path = path.resolve()
            return

    def _ensure_stage(self, task: TuiTaskState, stage_name: str) -> TuiStageState:
        for stage in task.stages:
            if stage.stage_name == stage_name:
                return stage
        stage = TuiStageState(stage_name=stage_name)
        task.stages.append(stage)
        return stage

    def _refresh_task_acceptance_from_issue_file(
        self,
        task: TuiTaskState,
        *,
        issue_files: tuple[Path, ...] | None = None,
        overwrite_empty_only: bool = False,
    ) -> None:
        if task.has_persisted_acceptance_state:
            return
        if overwrite_empty_only and task.acceptance_criteria_items:
            return

        section = None
        candidate_issue_files = issue_files or self._task_issue_files(task)
        if task.provider_issue_id is not None and task.workfile_path is not None:
            candidate_issue_files = _merge_paths(
                (task.workfile_path,), candidate_issue_files
            )
        for issue_file in candidate_issue_files:
            try:
                if task.issue_heading is not None:
                    section = find_issue_section_by_heading(
                        issue_file, task.issue_heading
                    )
                if section is None:
                    section = find_unique_issue_section_by_display_title(
                        issue_file, task.issue_title
                    )
            except OSError:
                continue
            if section is not None:
                break
        if section is None:
            return
        if task.issue_heading is None:
            self._register_task_title_alias(task, task.issue_title)
        task.issue_heading = section.title
        task.acceptance_criteria_items = section.acceptance_criteria_items
        task.acceptance_completed = section.acceptance_completed_count
        task.acceptance_total = section.acceptance_total_count

    def _refresh_usage_totals(self) -> None:
        for task in self.state.tasks:
            task.usage_totals = _sum_usage(
                [self._stage_usage_totals(stage) for stage in task.stages]
            )
        self.state.run_usage_totals = _sum_usage(
            [task.usage_totals for task in self.state.tasks]
        )
        current_task = self._current_task()
        self.state.current_task_usage_totals = (
            _copy_usage(current_task.usage_totals)
            if current_task is not None
            else UsageTotals()
        ) or UsageTotals()

    def _refresh_consumed_iterations(self) -> None:
        consumed_iterations = sum(
            1 for task in self.state.tasks if task.status != "todo"
        )
        with self._consumed_iterations_lock:
            self._consumed_iterations = consumed_iterations

    def _set_current_task(self, task: TuiTaskState) -> None:
        task_index = self._task_index_by_identity[task.stable_key]
        self.state.current_task_index = task_index
        if self._selection_follows_current or self.state.selected_task_index is None:
            self.state.selected_task_index = task_index

    def _reset_stage_for_retry(
        self, stage: TuiStageState, *, preserve_backend_result: bool = False
    ) -> None:
        if (
            stage.started_at is None
            and stage.finished_at is None
            and stage.token_usage is None
        ):
            return
        if stage.status not in {"completed", "failed", "interrupted"}:
            return
        if stage.token_usage is not None and not preserve_backend_result:
            stage.previous_attempt_usage_totals = (
                stage.previous_attempt_usage_totals + stage.token_usage
            )
        stage.failure_category = None
        stage.failure_message = None
        stage.finished_at = None
        if preserve_backend_result:
            return
        stage.elapsed_seconds = None
        stage.token_usage = None
        stage.returncode = None
        stage.final_report_present = None

    def _stage_usage_totals(self, stage: TuiStageState) -> UsageTotals:
        return stage.previous_attempt_usage_totals + (
            stage.token_usage or UsageTotals()
        )

    def _current_task(self) -> TuiTaskState | None:
        if self.state.current_task_index is None:
            return None
        if self.state.current_task_index >= len(self.state.tasks):
            return None
        return self.state.tasks[self.state.current_task_index]

    def _indexed_task_key(self, index: int | None) -> str | None:
        if index is None or not 0 <= index < len(self.state.tasks):
            return None
        return self.state.tasks[index].stable_key

    def _reindex_tasks(
        self,
        *,
        current_task_key: str | None = None,
        selected_task_key: str | None = None,
    ) -> None:
        if current_task_key is None:
            current_task_key = self._indexed_task_key(self.state.current_task_index)
        if selected_task_key is None:
            selected_task_key = self._indexed_task_key(self.state.selected_task_index)
        self.state.tasks.sort(key=lambda task: task.source_order)
        self._task_index_by_identity = {}
        self._task_index_by_file = {}
        for index, task in enumerate(self.state.tasks):
            for identity_key in _task_identity_keys_for_task(task):
                self._task_index_by_identity[identity_key] = index
            for issue_file in self._task_issue_files(task):
                self._task_index_by_file[issue_file] = index
        if current_task_key is not None:
            self.state.current_task_index = self._task_index_by_identity.get(
                current_task_key
            )
        elif not self.state.tasks:
            self.state.current_task_index = None
        if selected_task_key is not None:
            self.state.selected_task_index = self._task_index_by_identity.get(
                selected_task_key
            )
        elif self.state.tasks:
            self.state.selected_task_index = 0
        else:
            self.state.selected_task_index = None
