from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from jeeves_core.observer import HarnessEvent, PlannedTaskObserverEntry
from jeeves_core.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
)
from jeeves_core.reports import UsageTotals, extract_report_block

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
    acceptance_completed: int = 0
    acceptance_total: int = 0
    iteration_number: int | None = None
    status: TaskStatus = "todo"
    machine_state: str | None = None
    stages: list[TuiStageState] = field(default_factory=list)
    current_stage_name: str | None = None
    implementation_report_text: str | None = None
    review_report_text: str | None = None
    progress_log: list[TuiLogEntry] = field(default_factory=list)
    usage_totals: UsageTotals = field(default_factory=UsageTotals)
    failure_category: str | None = None
    failure_message: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    last_updated_at: str | None = None


@dataclass
class TuiSessionState:
    run_id: str | None = None
    status: str = "idle"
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
        self._task_index_by_file: dict[Path, int] = {}
        self._listeners: list[Callable[[], None]] = []
        self._selection_follows_current = True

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

    def on_event(self, event: HarnessEvent) -> None:
        state_changed = False

        try:
            if event.run_id is not None:
                self.state.run_id = event.run_id
                state_changed = True

            if event.event_type == "session_started":
                self.state.status = event.status or "running"
                self.state.started_at = event.timestamp
                state_changed = True
                return
            if event.event_type == "session_finished":
                self.state.status = event.status or "completed"
                self.state.finished_at = event.timestamp
                state_changed = True
                return
            if event.event_type == "planned_task_snapshot_available":
                self._apply_planned_tasks(event.planned_tasks)
                state_changed = True
                return
            if event.event_type == "issue_selected":
                task = self._ensure_task(event)
                if event.iteration_number is not None:
                    task.iteration_number = event.iteration_number
                task.status = "in_progress"
                task.machine_state = event.status
                task.started_at = task.started_at or event.timestamp
                task.last_updated_at = event.timestamp
                self._set_current_task(task.issue_file)
                self.state.current_stage_name = None
                self.state.current_task_usage_totals = UsageTotals()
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
                self._set_current_task(task.issue_file)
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
                self._refresh_usage_totals()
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
                self._set_current_task(stage_task.issue_file)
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
                if finished_task.current_stage_name == event.stage_name:
                    finished_task.current_stage_name = None
                if self.state.current_stage_name == event.stage_name:
                    self.state.current_stage_name = None
                self._refresh_usage_totals()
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
                "backend_tool_use",
                "backend_step_started",
                "backend_step_finished",
                "backend_debug",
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
                state_changed = True
        finally:
            if state_changed:
                self.notify_changed()

    def _apply_planned_tasks(
        self, planned_tasks: tuple[PlannedTaskObserverEntry, ...]
    ) -> None:
        existing_by_file = {task.issue_file: task for task in self.state.tasks}
        tasks: list[TuiTaskState] = []
        for entry in sorted(planned_tasks, key=lambda item: item.source_order):
            task = existing_by_file.get(entry.issue_file)
            if task is None:
                task = TuiTaskState(
                    issue_file=entry.issue_file,
                    issue_title=entry.issue_title,
                    source_order=entry.source_order,
                )
            task.issue_title = entry.issue_title
            task.source_order = entry.source_order
            task.acceptance_completed = entry.acceptance_completed
            task.acceptance_total = entry.acceptance_total
            if task.machine_state is None:
                task.status = "todo"
            tasks.append(task)

        self.state.tasks = tasks
        self._reindex_tasks()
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
        task.progress_log.append(
            TuiLogEntry(
                timestamp=event.timestamp,
                event_type=event.event_type,
                message=message,
                stage_name=task.current_stage_name,
            )
        )
        if len(task.progress_log) > self.max_live_messages:
            task.progress_log = task.progress_log[-self.max_live_messages :]
        task.last_updated_at = event.timestamp

        if event.event_type == "backend_text":
            self._capture_report_text(task, message)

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
        if event.event_type == "backend_tool_use":
            tool_name = event.tool_name or "unknown"
            title = event.tool_title or tool_name
            status = f" [{event.tool_status}]" if event.tool_status else ""
            return f"Tool: {title} ({tool_name}){status}"
        if event.event_type == "backend_step_started":
            return "Step started"
        if event.event_type == "backend_step_finished":
            reason = event.step_reason or "unknown"
            return f"Step finished: {reason}"
        if event.event_type == "backend_debug":
            return event.message or event.raw_line
        return None

    def _task_for_stage_event(self, event: HarnessEvent) -> TuiTaskState | None:
        if event.issue_file is not None:
            return self._ensure_task(event)
        return self._current_task()

    def _ensure_task(self, event: HarnessEvent) -> TuiTaskState:
        issue_file = event.issue_file
        if issue_file is None:
            current_task = self._current_task()
            if current_task is None:
                raise ValueError(
                    "event missing issue_file and no current task available"
                )
            return current_task

        task_index = self._task_index_by_file.get(issue_file)
        if task_index is not None:
            return self.state.tasks[task_index]

        source_order = len(self.state.tasks)
        task = TuiTaskState(
            issue_file=issue_file,
            issue_title=event.issue_title or issue_file.name,
            source_order=source_order,
        )
        self.state.tasks.append(task)
        self._reindex_tasks()
        return task

    def _ensure_stage(self, task: TuiTaskState, stage_name: str) -> TuiStageState:
        for stage in task.stages:
            if stage.stage_name == stage_name:
                return stage
        stage = TuiStageState(stage_name=stage_name)
        task.stages.append(stage)
        return stage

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

    def _set_current_task(self, issue_file: Path) -> None:
        task_index = self._task_index_by_file[issue_file]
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

    def _reindex_tasks(self) -> None:
        current_issue_file = None
        selected_issue_file = None
        if (
            self.state.current_task_index is not None
            and self.state.current_task_index < len(self.state.tasks)
        ):
            current_issue_file = self.state.tasks[
                self.state.current_task_index
            ].issue_file
        if (
            self.state.selected_task_index is not None
            and self.state.selected_task_index < len(self.state.tasks)
        ):
            selected_issue_file = self.state.tasks[
                self.state.selected_task_index
            ].issue_file
        self.state.tasks.sort(key=lambda task: task.source_order)
        self._task_index_by_file = {
            task.issue_file: index for index, task in enumerate(self.state.tasks)
        }
        if current_issue_file is not None:
            self.state.current_task_index = self._task_index_by_file[current_issue_file]
        elif not self.state.tasks:
            self.state.current_task_index = None
        if selected_issue_file is not None:
            self.state.selected_task_index = self._task_index_by_file[
                selected_issue_file
            ]
        elif self.state.tasks:
            self.state.selected_task_index = 0
        else:
            self.state.selected_task_index = None
