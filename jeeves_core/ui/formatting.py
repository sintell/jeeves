from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual.binding import Binding

from jeeves_core.core.reports import UsageTotals
from jeeves_core.issues.acceptance import AcceptanceCriterionRecord

from .state import TuiLogEntry, TuiTaskState

STATUS_LABELS = {
    "todo": "TODO",
    "in_progress": "IN PROGRESS",
    "completed": "COMPLETED",
    "failed": "FAILED",
    "interrupted": "INTERRUPTED",
}


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status.replace("_", " ").upper())


def _format_task_summary(task: TuiTaskState, visible_index: int) -> str:
    order_label = f"Task {visible_index + 1}"
    if task.iteration_number is not None:
        order_label += f" | Iteration {task.iteration_number}"
    cycle_summary = _cycle_summary(task)
    if cycle_summary is not None:
        order_label += f" | {cycle_summary}"
    status_line = (
        f"{_status_label(task.status)} | Acceptance "
        f"{task.acceptance_completed}/{task.acceptance_total}"
    )
    follow_up_summary = _follow_up_summary(task)
    if follow_up_summary is not None:
        status_line += f" | {follow_up_summary}"
    return f"{task.issue_title}\n{order_label}\n{status_line}"


def _format_stage_summary(task: TuiTaskState) -> str:
    if not task.stages:
        return "Stages\nNo stages started yet."
    lines = ["Stages"]
    for stage in task.stages:
        lines.append(f"{stage.stage_name}: {_status_label(stage.status)}")
    return "\n".join(lines)


def _format_acceptance_criteria(task: TuiTaskState) -> str:
    lines = ["Acceptance criteria"]
    acceptance_lines = _acceptance_lines(task)
    if not acceptance_lines:
        lines.append("No acceptance criteria loaded.")
        return "\n".join(lines)
    lines.extend(acceptance_lines)
    return "\n".join(lines)


def _acceptance_lines(task: TuiTaskState) -> list[str]:
    if task.has_persisted_acceptance_state:
        return [
            _format_acceptance_record(record)
            for record in task.acceptance_records
            if record.state == "active"
        ]
    return [
        f"{'[x]' if item.checked else '[ ]'} {item.text}"
        for item in task.acceptance_criteria_items
    ]


def _format_acceptance_record(record: AcceptanceCriterionRecord) -> str:
    marker = "[x]" if record.checked else "[ ]"
    text = record.text
    if record.kind == "review_note" and not text.startswith("[Review note]"):
        text = f"[Review note] {text}"
    if record.kind == "closeout" and not text.startswith("[Closeout]"):
        text = f"[Closeout] {text}"
    return f"{marker} {text}"


def _cycle_summary(task: TuiTaskState) -> str | None:
    if task.current_issue_cycle is None or task.max_issue_cycles is None:
        return None
    return f"Cycle {task.current_issue_cycle}/{task.max_issue_cycles}"


def _follow_up_summary(task: TuiTaskState) -> str | None:
    if task.current_issue_cycle is None or task.current_issue_cycle <= 1:
        return None
    return "FOLLOW-UP"


def _follow_up_detail_line(task: TuiTaskState) -> str | None:
    if task.current_issue_cycle is None or task.current_issue_cycle <= 1:
        return None
    open_count = task.acceptance_total - task.acceptance_completed
    if open_count > 0:
        return (
            "Follow-up cycle: unresolved acceptance criteria remained after review "
            f"({open_count} open)."
        )
    return "Follow-up cycle: issue re-entered after unresolved acceptance review."


def _source_summary_lines(task: TuiTaskState) -> list[str]:
    if task.provider_issue_id is None:
        return [f"File: {task.issue_file}"]

    source = task.source_label or task.provider_issue_ref or task.issue_title
    lines = [f"Source: {source}"]
    if task.workfile_path is not None:
        lines.append(f"Workfile: {task.workfile_path}")
    return lines


def _format_failure_summary(
    task: TuiTaskState, artifact_paths: tuple[Path, ...]
) -> str:
    lines = ["Failure"]
    if task.failure_category is not None:
        lines.append(f"Category: {task.failure_category}")
    if task.failure_message is not None:
        lines.append(f"Message: {task.failure_message}")
    if artifact_paths:
        lines.append("Artifacts:")
        lines.extend(str(path) for path in artifact_paths)
    return "\n".join(lines)


def _format_activity_timestamp(value: str | None) -> str:
    parsed = _parse_timestamp(value)
    if parsed is None:
        return "unknown time"
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _format_log_entry(entry: TuiLogEntry) -> str:
    prefix = ""
    if entry.event_type == "backend_thought":
        prefix = "thought: "
    elif entry.event_type == "backend_tool_use":
        prefix = "tool: "
    elif entry.event_type == "backend_started":
        prefix = "backend: "
    elif entry.event_type == "backend_debug":
        prefix = "debug: "

    return prefix + entry.message


def _render_log_entry(entry: TuiLogEntry) -> Text:
    text = Text()
    text.append(f"{_format_activity_timestamp(entry.timestamp)} ", style="dim")
    text.append(_format_log_entry(entry))
    return text


def _render_progress_log(entries: list[TuiLogEntry]) -> str | Text:
    if not entries:
        return "No activity yet."

    text = Text()
    for index, entry in enumerate(entries):
        if index:
            text.append("\n\n")
        text.append_text(_render_log_entry(entry))
    return text


def _format_agent_todo_list(task: TuiTaskState) -> str:
    if not task.agent_todos:
        return "No todo snapshot yet."

    lines: list[str] = []
    for todo in task.agent_todos:
        markers: list[str] = []
        if todo.status is not None:
            markers.append(todo.status)
        if todo.priority is not None:
            markers.append(todo.priority)
        prefix = " | ".join(markers)
        lines.append(f"[{prefix}] {todo.content}" if prefix else todo.content)
    return "\n".join(lines)


def _visible_progress_entries(entries: list[TuiLogEntry]) -> list[TuiLogEntry]:
    return [
        entry
        for entry in entries
        if entry.event_type not in {"backend_step_started", "backend_step_finished"}
    ]


def _parse_timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _elapsed_seconds(
    started_at: str | None, finished_at: str | None, now: datetime
) -> int | None:
    started = _parse_timestamp(started_at)
    if started is None:
        return None
    finished = _parse_timestamp(finished_at) or now
    seconds = int((finished - started).total_seconds())
    return max(seconds, 0)


def _format_elapsed(seconds: int | None) -> str:
    if seconds is None:
        return "00:00:00"
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _format_usage_summary(usage: UsageTotals) -> str:
    cache_summary = f"{usage.cache_read_tokens}/{usage.cache_write_tokens}"
    return (
        f"{usage.total_tokens} "
        f"(i:{usage.input_tokens} o:{usage.output_tokens} "
        f"r:{usage.reasoning_tokens} c:{cache_summary})"
    )


def _binding_key_label(binding: Binding) -> str:
    key = binding.key_display or binding.key
    return "?" if key == "question_mark" else key
