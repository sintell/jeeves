from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, cast

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.events import Resize
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Static

from jeeves_core.core.reports import UsageTotals
from jeeves_core.issues.tracker import AcceptanceCriterionRecord
from jeeves_core.ui.commit_report import (
    format_commit_report,
    load_commit_report_cache_state,
    load_commit_report_for_task,
)
from jeeves_core.ui.state import TuiLogEntry, TuiSessionStateStore, TuiTaskState

STATUS_LABELS = {
    "todo": "TODO",
    "in_progress": "IN PROGRESS",
    "completed": "COMPLETED",
    "failed": "FAILED",
    "interrupted": "INTERRUPTED",
}

DETAIL_VIEW = "detail"
PROGRESS_VIEW = "progress"
REPORT_VIEW = "report"
HELP_VIEW_TITLE = "Keyboard Help"
CommitReportCacheKey = tuple[
    Path,
    str | None,
    int | None,
    Path | None,
    int | None,
    Path | None,
    str | None,
]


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


class KeybindingHelpScreen(ModalScreen[None]):
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("question_mark", "close", show=False),
    ]

    CSS = """
    KeybindingHelpScreen {
        align: center middle;
        background: $background 60%;
    }

    #keybinding-help-dialog {
        width: 90%;
        max-width: 72;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }

    #keybinding-help-title {
        margin-bottom: 1;
        text-style: bold;
        color: $accent;
    }

    #keybinding-help-subtitle {
        margin-bottom: 1;
        color: $text-muted;
    }

    #keybinding-help-list {
        height: auto;
        max-height: 1fr;
    }

    .keybinding-help-entry {
        width: 100%;
        height: auto;
        margin-bottom: 1;
    }

    .keybinding-help-key {
        width: 18;
        min-width: 12;
        margin-right: 1;
        color: $warning;
        text-style: bold;
    }

    .keybinding-help-description {
        width: 1fr;
        color: $text;
    }
    """

    def __init__(self, entries: tuple[tuple[str, str], ...]) -> None:
        super().__init__()
        self._entries = entries

    def compose(self) -> ComposeResult:
        with Vertical(id="keybinding-help-dialog"):
            yield Static(HELP_VIEW_TITLE, id="keybinding-help-title")
            yield Static(
                "Press Escape or ? to close.",
                id="keybinding-help-subtitle",
            )
            with VerticalScroll(id="keybinding-help-list"):
                for index, (key, description) in enumerate(self._entries, start=1):
                    with Horizontal(
                        classes="keybinding-help-entry",
                        id=f"keybinding-help-entry-{index}",
                    ):
                        yield Static(key, classes="keybinding-help-key")
                        yield Static(description, classes="keybinding-help-description")

    def action_close(self) -> None:
        self.dismiss()

    def on_key(self, event: events.Key) -> None:
        if event.key in {"?", "question_mark"}:
            event.stop()
            self.dismiss()


class TaskCard(Static):
    can_focus = True

    def __init__(self, task_index: int, task: TuiTaskState, *, classes: str) -> None:
        super().__init__(
            _format_task_summary(task, task_index),
            id=f"task-card-{task_index}",
            classes=classes,
        )
        self.task_index = task_index

    def on_mount(self) -> None:
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app._schedule_below_fold_count_refresh()

    def on_click(self, event: events.Click) -> None:
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app.select_task(self.task_index)
            self.focus()
            event.stop()


class TaskColumn(VerticalScroll):
    def on_mount(self) -> None:
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app._schedule_below_fold_count_refresh()

    def on_resize(self, event: Resize) -> None:
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app._schedule_below_fold_count_refresh()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app._schedule_below_fold_count_refresh()


class DetailPanel(Vertical):
    def __init__(
        self,
        title: str,
        *children: Widget,
        id: str | None = None,
        classes: str = "panel",
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._title = title
        self._panel_children = children

    def compose(self) -> ComposeResult:
        yield Static(self._title, classes="panel-title")
        for child in self._panel_children:
            yield child


class ScrollDetailPanel(VerticalScroll):
    def __init__(
        self,
        title: str,
        *children: Widget,
        id: str | None = None,
        classes: str = "panel",
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._title = title
        self._panel_children = children

    def compose(self) -> ComposeResult:
        yield Static(self._title, classes="panel-title")
        for child in self._panel_children:
            yield child


class DetailScrollBody(VerticalScroll):
    def __init__(
        self,
        *children: Widget,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self._scroll_children = children

    def compose(self) -> ComposeResult:
        for child in self._scroll_children:
            yield child


class JeevesHarnessApp(App[None]):
    """Textual harness layout shell for planned tasks, progress, and footer metrics."""

    BINDINGS = [
        Binding("up", "select_previous_task", "Previous task", priority=True),
        Binding("down", "select_next_task", "Next task", priority=True),
        Binding("c", "select_current_task", "Current task", priority=True),
        Binding("pageup", "scroll_detail_page_up", "Main pane up", priority=True),
        Binding(
            "pagedown",
            "scroll_detail_page_down",
            "Main pane down",
            priority=True,
        ),
        Binding("home", "scroll_detail_home", "Main pane top", priority=True),
        Binding("end", "scroll_detail_end", "Main pane bottom", priority=True),
        Binding("ctrl+q", "request_quit", "Quit"),
        Binding(
            "tab",
            "toggle_detail_view",
            "Toggle progress/detail",
            priority=True,
        ),
        Binding("?", "show_keybinding_help", "Help", priority=True),
        Binding("r", "toggle_report_view", "Toggle commit report", priority=True),
    ]

    CSS = """
    #harness-screen {
        width: 100%;
        height: 100%;
        layout: vertical;
        background: $surface;
        color: $text;
    }

    #harness-columns {
        width: 100%;
        height: 1fr;
        layout: horizontal;
    }

    #harness-columns.compact {
        layout: vertical;
    }

    .panel {
        padding: 1;
        border: round $panel;
        background: $boost;
    }

    #task-column-panel {
        width: 32;
        height: 100%;
        min-width: 24;
        overflow: hidden;
    }

    #task-column-body {
        width: 100%;
        height: 1fr;
        layout: vertical;
        overflow: hidden;
    }

    #task-completed-count {
        height: auto;
        margin-bottom: 1;
        color: $text-muted;
    }

    #task-below-fold-count {
        height: auto;
        margin-top: 1;
        color: $text-muted;
    }

    #task-column {
        width: 100%;
        height: 1fr;
        min-height: 0;
        background: transparent;
        scrollbar-size: 0 0;
    }

    #detail-column {
        width: 1fr;
        height: 100%;
        min-height: 0;
        overflow: hidden;
    }

    #harness-columns.compact .panel {
        width: 100%;
        min-height: 8;
    }

    #harness-columns.compact #task-column-panel {
        height: 1fr;
    }

    #harness-columns.compact #detail-column {
        height: 1fr;
    }

    .panel-title {
        height: auto;
        margin-bottom: 1;
        text-style: bold;
        color: $accent;
    }

    .placeholder {
        color: $text-muted;
    }

    .task-card {
        margin-bottom: 1;
        padding: 0 1;
        border-left: solid $accent;
        width: 100%;
    }

    .task-card.is-completed {
        color: $text-muted;
        border-left: solid $panel-lighten-1;
    }

    .task-card:hover {
        background: $surface-lighten-1;
    }

    .task-card:focus {
        border: round $accent;
    }

    .task-card.is-selected {
        color: $text;
        background: $accent 18%;
        border-left: heavy $accent;
    }

    .task-card.is-current {
        color: $text;
        border-left: heavy $success;
    }

    .detail-block {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        padding-bottom: 1;
        border-bottom: solid $panel;
    }

    .detail-heading {
        height: auto;
        text-style: bold;
        color: $text;
    }

    #detail-body {
        width: 100%;
        height: 100%;
        min-height: 0;
        layout: vertical;
    }

    #detail-view-panel {
        width: 100%;
        height: 100%;
        min-height: 0;
        scrollbar-size: 0 0;
    }

    #detail-progress-layout {
        width: 100%;
        height: 100%;
        min-height: 0;
        layout: vertical;
    }

    .progress-panel {
        width: 100%;
        height: auto;
        margin-bottom: 1;
    }

    .progress-panel:last-child {
        margin-bottom: 0;
    }

    #detail-progress-issue-panel,
    #detail-progress-response-panel,
    #detail-progress-todo-panel {
        height: auto;
    }

    #detail-progress-activity-panel {
        height: 1fr;
        min-height: 6;
    }

    #detail-progress-activity-scroll {
        height: 1fr;
        min-height: 4;
        scrollbar-size: 0 0;
    }

    #harness-columns.compact #detail-progress-layout {
        height: 1fr;
    }

    #harness-footer {
        width: 100%;
        height: auto;
        min-height: 3;
        padding: 0 1;
        border-top: heavy $panel;
        background: $surface;
        color: $text-muted;
    }
    """

    COMPACT_WIDTH = 80

    def __init__(
        self,
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[["JeevesHarnessApp"], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.state_store = state_store or TuiSessionStateStore()
        self._on_mount_callback = on_mount_callback
        self._on_quit_requested = on_quit_requested
        self._state_refresh_pending = False
        self._state_refresh_again = False
        self._task_region_signature: tuple[object, ...] | None = None
        self._detail_region_signature: tuple[object, ...] | None = None
        self._footer_region_signature: str | None = None
        self._detail_view_overrides: dict[str, str] = {}
        self._report_return_views: dict[str, str] = {}
        self._detail_scroll_context: tuple[str, str] | None = None
        self._detail_scroll_restore_token = 0
        self._commit_report_cache: dict[CommitReportCacheKey, str] = {}
        self._footer_timer: Timer | None = None
        self._below_fold_count_refresh_pending = False

    def compose(self) -> ComposeResult:
        with Vertical(id="harness-screen"):
            with Horizontal(id="harness-columns"):
                with Vertical(id="task-column-panel", classes="panel"):
                    yield Static("Planned Tasks", classes="panel-title")
                    yield Static(
                        self._completed_count_text(),
                        id="task-completed-count",
                    )
                    with Vertical(id="task-column-body"):
                        with TaskColumn(id="task-column"):
                            yield from self._task_widgets()
                        yield Static(
                            self._below_fold_count_text(), id="task-below-fold-count"
                        )
                with Vertical(id="detail-column"):
                    with Vertical(id="detail-body"):
                        for widget in self._detail_widgets():
                            yield widget
            yield Static(self._footer_text(), id="harness-footer")

    def on_mount(self) -> None:
        self.state_store.add_listener(self._queue_state_refresh)
        self._footer_timer = self.set_interval(1.0, self._queue_state_refresh)
        self._sync_layout_mode(self.size.width)
        self._queue_state_refresh()
        self.call_after_refresh(self._schedule_below_fold_count_refresh)
        if self._on_mount_callback is not None:
            self._on_mount_callback(self)

    def on_unmount(self) -> None:
        self.state_store.remove_listener(self._queue_state_refresh)
        if self._footer_timer is not None:
            self._footer_timer.stop()
            self._footer_timer = None

    def on_resize(self, event: Resize) -> None:
        self._sync_layout_mode(event.size.width)
        self.call_after_refresh(self._schedule_below_fold_count_refresh)

    def action_select_next_task(self) -> None:
        self.state_store.select_next_task()

    def action_select_previous_task(self) -> None:
        self.state_store.select_previous_task()

    def action_select_current_task(self) -> None:
        state = self.state_store.state
        was_following_current = getattr(
            self.state_store, "_selection_follows_current", False
        )
        selected_task_index = state.selected_task_index
        current_task_index = state.current_task_index

        changed = self.state_store.select_current_task()
        if (
            changed
            and not was_following_current
            and selected_task_index == current_task_index
            and state.selected_task_index == state.current_task_index
        ):
            self.call_after_refresh(self._auto_follow_task_list)

    def action_scroll_detail_page_up(self) -> None:
        scroll_target = self._detail_scroll_target()
        if scroll_target is not None:
            scroll_target.scroll_page_up(animate=False)

    def action_scroll_detail_page_down(self) -> None:
        scroll_target = self._detail_scroll_target()
        if scroll_target is not None:
            scroll_target.scroll_page_down(animate=False)

    def action_scroll_detail_home(self) -> None:
        scroll_target = self._detail_scroll_target()
        if scroll_target is not None:
            scroll_target.scroll_home(animate=False, immediate=True, y_axis=True)

    def action_scroll_detail_end(self) -> None:
        scroll_target = self._detail_scroll_target()
        if scroll_target is not None:
            scroll_target.scroll_end(animate=False, immediate=True, y_axis=True)

    def select_task(self, task_index: int) -> None:
        self.state_store.select_task_by_index(task_index)

    def action_toggle_detail_view(self) -> None:
        task = self._selected_task()
        if task is None:
            return
        task_key = task.stable_key
        current_view = self._effective_detail_view(task)
        if current_view == REPORT_VIEW:
            current_view = self._report_return_views.get(
                task_key, self._default_detail_view(task)
            )
        next_view = DETAIL_VIEW if current_view == PROGRESS_VIEW else PROGRESS_VIEW
        self._report_return_views.pop(task_key, None)
        if next_view == self._default_detail_view(task):
            self._detail_view_overrides.pop(task_key, None)
        else:
            self._detail_view_overrides[task_key] = next_view
        self._queue_state_refresh()

    def action_toggle_report_view(self) -> None:
        task = self._selected_task()
        if task is None:
            return
        task_key = task.stable_key
        current_view = self._effective_detail_view(task)
        if current_view == REPORT_VIEW:
            return_view = self._report_return_views.pop(
                task_key, self._default_detail_view(task)
            )
            if return_view == self._default_detail_view(task):
                self._detail_view_overrides.pop(task_key, None)
            else:
                self._detail_view_overrides[task_key] = return_view
            self._queue_state_refresh()
            return

        self._report_return_views[task_key] = current_view
        self._detail_view_overrides[task_key] = REPORT_VIEW
        self._queue_state_refresh()

    def action_show_keybinding_help(self) -> None:
        if isinstance(self.screen, KeybindingHelpScreen):
            self.pop_screen()
            return
        self.push_screen(KeybindingHelpScreen(self._keybinding_help_entries()))

    def action_request_quit(self) -> None:
        if self._on_quit_requested is not None:
            self._on_quit_requested()
        self.exit()

    async def refresh_from_state_store(self) -> None:
        try:
            if not self.is_attached:
                return

            task_column = self.query_one("#task-column", TaskColumn)
            completed_count = self.query_one("#task-completed-count", Static)
            below_fold_count = self.query_one("#task-below-fold-count", Static)
            detail_body = self.query_one("#detail-body", Vertical)
            footer = self.query_one("#harness-footer", Static)

            completed_count.update(self._completed_count_text())
            below_fold_count.update(self._below_fold_count_text())

            task_signature = self._build_task_region_signature()
            if task_signature != self._task_region_signature:
                await task_column.remove_children()
                await task_column.mount_all(self._task_widgets())
                self._task_region_signature = task_signature
                self.call_after_refresh(self._auto_follow_task_list)

            detail_signature = self._build_detail_region_signature()
            if detail_signature != self._detail_region_signature:
                detail_context = self._detail_scroll_key()
                previous_context = self._detail_scroll_context
                scroll_y = 0.0
                auto_follow_progress = False
                scroll_widget = self._scroll_widget_for_context(previous_context)
                if scroll_widget is not None:
                    scroll_y = scroll_widget.scroll_y
                    if (
                        previous_context is not None
                        and previous_context[1] == PROGRESS_VIEW
                    ):
                        auto_follow_progress = self._should_auto_follow_progress(
                            scroll_widget
                        )
                await detail_body.remove_children()
                await detail_body.mount_all(self._detail_widgets())
                self._detail_region_signature = detail_signature
                self._detail_scroll_context = detail_context
                self._schedule_detail_scroll_restore(
                    detail_context=detail_context,
                    previous_context=previous_context,
                    scroll_y=scroll_y,
                    auto_follow_progress=auto_follow_progress,
                )

            footer_signature = self._footer_text()
            if footer_signature != self._footer_region_signature:
                footer.update(footer_signature)
                self._footer_region_signature = footer_signature
            self.call_after_refresh(self._schedule_below_fold_count_refresh)
        finally:
            refresh_again = self._state_refresh_again
            self._state_refresh_pending = False
            self._state_refresh_again = False
            if refresh_again and self.is_attached:
                self._queue_state_refresh()

    def _sync_layout_mode(self, width: int) -> None:
        columns = self.query_one("#harness-columns", Horizontal)
        if width < self.COMPACT_WIDTH:
            columns.add_class("compact")
            return
        columns.remove_class("compact")

    def _queue_state_refresh(self) -> None:
        if not self.is_attached:
            return
        if self._state_refresh_pending:
            self._state_refresh_again = True
            return
        self._state_refresh_pending = True
        self.call_after_refresh(self.refresh_from_state_store)

    def _build_task_region_signature(self) -> tuple[object, ...]:
        state = self.state_store.state
        if not state.tasks:
            return ("empty",)

        return tuple(
            (
                task.issue_file,
                task.stable_key,
                task.issue_title,
                task.source_order,
                task.iteration_number,
                task.current_issue_cycle,
                task.max_issue_cycles,
                task.status,
                task.acceptance_completed,
                task.acceptance_total,
                index == state.selected_task_index,
                index == state.current_task_index,
            )
            for index, task in enumerate(state.tasks)
        )

    def _current_task_pin_index(self) -> int | None:
        state = self.state_store.state
        tasks = state.tasks
        if (
            not getattr(self.state_store, "_selection_follows_current", False)
            or not tasks
            or state.current_task_index is None
            or state.selected_task_index != state.current_task_index
            or not 0 <= state.current_task_index < len(tasks)
        ):
            return None

        if tasks[state.current_task_index].status != "in_progress":
            return None

        return state.current_task_index

    def _task_list_anchor_index(self) -> int:
        state = self.state_store.state
        tasks = state.tasks
        if not tasks:
            return 0

        current_task_index = self._current_task_pin_index()
        if current_task_index is not None:
            return current_task_index

        selected_task_index = state.selected_task_index
        if selected_task_index is not None and 0 <= selected_task_index < len(tasks):
            return selected_task_index

        return 0

    def _completed_count_text(self) -> str:
        tasks = self.state_store.state.tasks
        anchor_index = self._task_list_anchor_index()
        completed_count = sum(
            1 for task in tasks[:anchor_index] if task.status == "completed"
        )
        return f"{completed_count} completed"

    def _below_fold_count_text(self) -> str:
        return f"{self._below_fold_task_count()} more"

    def _below_fold_task_count(self) -> int:
        if not self.state_store.state.tasks:
            return 0

        try:
            task_column = self.query_one("#task-column", VerticalScroll)
        except NoMatches:
            return 0

        viewport_height = task_column.scrollable_content_region.height
        if viewport_height <= 0:
            return 0

        viewport_bottom = task_column.scroll_y + viewport_height
        return sum(
            1
            for task_card in task_column.query(TaskCard)
            if task_card.virtual_region_with_margin.y >= viewport_bottom
        )

    def _task_widgets(self) -> list[Widget]:
        state = self.state_store.state
        if not state.tasks:
            empty_text = "No planned tasks yet.\nWatching issue source for changes."
            if state.status == "waiting":
                empty_text = (
                    "No actionable tasks right now.\nWaiting for issue source changes."
                )
            return [
                Static(
                    empty_text,
                    id="task-empty-state",
                    classes="placeholder",
                )
            ]

        widgets: list[Widget] = []
        for index, task in enumerate(state.tasks):
            classes = "task-card"
            if task.status == "completed":
                classes += " is-completed"
            if index == state.selected_task_index:
                classes += " is-selected"
            if index == state.current_task_index:
                classes += " is-current"
            widgets.append(TaskCard(index, task, classes=classes))
        return widgets

    def _auto_follow_task_list(self) -> None:
        if self._pin_current_task_card_to_top():
            self._schedule_below_fold_count_refresh()
            return
        self._scroll_selected_task_card_into_view()
        self._schedule_below_fold_count_refresh()

    def _pin_current_task_card_to_top(self) -> bool:
        current_task_index = self._current_task_pin_index()
        if current_task_index is None:
            return False

        try:
            task_column = self.query_one("#task-column", VerticalScroll)
            task_card = self.query_one(f"#task-card-{current_task_index}", TaskCard)
        except NoMatches:
            return False

        task_column.scroll_to_widget(
            task_card,
            animate=False,
            immediate=True,
            top=True,
        )
        return True

    def _scroll_selected_task_card_into_view(self) -> bool:
        state = self.state_store.state
        if not state.tasks or state.selected_task_index is None:
            return False

        try:
            task_column = self.query_one("#task-column", VerticalScroll)
            task_card = self.query_one(
                f"#task-card-{state.selected_task_index}", TaskCard
            )
        except NoMatches:
            return False

        task_column.scroll_to_widget(task_card, animate=False, immediate=True)
        return True

    def _detail_column(self) -> VerticalScroll:
        return self.query_one("#detail-view-panel", VerticalScroll)

    def _detail_scroll_target(self) -> VerticalScroll | None:
        return self._scroll_widget_for_context(self._detail_scroll_key())

    def _scroll_widget_for_context(
        self, context: tuple[str, str] | None
    ) -> VerticalScroll | None:
        target_id = "#detail-view-panel"
        if context is not None and context[1] == PROGRESS_VIEW:
            target_id = "#detail-progress-activity-scroll"
        try:
            return self.query_one(target_id, VerticalScroll)
        except NoMatches:
            return None

    def _schedule_below_fold_count_refresh(self) -> None:
        if not self.is_attached or self._below_fold_count_refresh_pending:
            return

        self._below_fold_count_refresh_pending = True

        def refresh() -> None:
            self._below_fold_count_refresh_pending = False
            if not self.is_attached:
                return
            try:
                below_fold_count = self.query_one("#task-below-fold-count", Static)
            except NoMatches:
                return
            below_fold_count.update(self._below_fold_count_text())

        self.call_later(refresh)

    def _keybinding_help_entries(self) -> tuple[tuple[str, str], ...]:
        entries: list[tuple[str, str]] = []
        active_bindings = self.active_bindings

        for configured_binding in self.BINDINGS:
            binding = cast(Binding, configured_binding)
            active_binding = active_bindings.get(binding.key)
            if active_binding is not None:
                if active_binding.binding.action == binding.action:
                    if (
                        active_binding.enabled
                        and active_binding.binding.show
                        and active_binding.binding.description
                    ):
                        entries.append(
                            (
                                _binding_key_label(active_binding.binding),
                                active_binding.binding.description,
                            )
                        )
                    continue
                if active_binding.binding.show:
                    continue

            if not binding.show or not binding.description:
                continue
            if not self._check_action_state(binding.action, self):
                continue
            entries.append((_binding_key_label(binding), binding.description))

        return tuple(entries)

    def _schedule_detail_scroll_restore(
        self,
        *,
        detail_context: tuple[str, str] | None,
        previous_context: tuple[str, str] | None,
        scroll_y: float,
        auto_follow_progress: bool,
    ) -> None:
        self._detail_scroll_restore_token += 1
        restore_token = self._detail_scroll_restore_token

        def restore() -> None:
            if (
                restore_token != self._detail_scroll_restore_token
                or not self.is_attached
            ):
                return
            detail_column = self._scroll_widget_for_context(detail_context)
            if detail_column is None:
                return
            if detail_context != previous_context:
                if detail_context is not None and detail_context[1] == PROGRESS_VIEW:
                    detail_column.scroll_end(animate=False, immediate=True, y_axis=True)
                else:
                    detail_column.scroll_to(y=0, animate=False, immediate=True)
                return
            if detail_context is not None and detail_context[1] == PROGRESS_VIEW:
                if auto_follow_progress:
                    detail_column.scroll_end(animate=False, immediate=True, y_axis=True)
                else:
                    detail_column.scroll_to(y=scroll_y, animate=False, immediate=True)
                return
            detail_column.scroll_to(y=scroll_y, animate=False, immediate=True)

        self.call_after_refresh(restore)

    def _detail_widgets(self) -> list[Widget]:
        task = self._selected_task()
        if task is None:
            return [
                Static(
                    self._detail_placeholder_text(),
                    id="detail-placeholder",
                    classes="placeholder",
                )
            ]
        effective_view = self._effective_detail_view(task)
        if effective_view == PROGRESS_VIEW:
            return self._progress_widgets(task)
        if effective_view == REPORT_VIEW:
            return self._report_widgets(task)

        return self._detail_view_widgets(task)

    def _detail_view_widgets(self, task: TuiTaskState) -> list[Widget]:
        summary_lines = [
            *_source_summary_lines(task),
            f"Status: {_status_label(task.status)}",
            f"Acceptance: {task.acceptance_completed}/{task.acceptance_total}",
        ]
        cycle_summary = _cycle_summary(task)
        if cycle_summary is not None:
            summary_lines.append(cycle_summary)
        follow_up_line = _follow_up_detail_line(task)
        if follow_up_line is not None:
            summary_lines.append(follow_up_line)
        summary_lines.extend(
            [
                f"Current stage: {task.current_stage_name or 'none'}",
                "View: details (press Tab for progress, r for commit report)",
            ]
        )
        artifact_paths = self._artifact_paths_for_task(task)

        widgets: list[Widget] = [
            Static(
                task.issue_title,
                id="detail-task-title",
                classes="detail-heading",
            ),
            Static(
                "\n".join(summary_lines),
                id="detail-summary",
                classes="detail-block",
            ),
            Static(
                _format_stage_summary(task),
                id="detail-stages",
                classes="detail-block",
            ),
            Static(
                _format_acceptance_criteria(task),
                id="detail-acceptance-criteria",
                classes="detail-block",
                markup=False,
            ),
        ]

        if task.status in {"failed", "interrupted"}:
            widgets.append(
                Static(
                    _format_failure_summary(task, artifact_paths),
                    id="detail-failure",
                    classes="detail-block",
                )
            )
        if task.implementation_report_text is not None:
            widgets.append(
                Static(
                    "Implementation report\n" + task.implementation_report_text,
                    id="detail-implementation-report",
                    classes="detail-block",
                )
            )
        if task.review_report_text is not None:
            widgets.append(
                Static(
                    "Review report\n" + task.review_report_text,
                    id="detail-review-report",
                    classes="detail-block",
                )
            )
        return [
            ScrollDetailPanel("Detail & Progress", *widgets, id="detail-view-panel")
        ]

    def _progress_widgets(self, task: TuiTaskState) -> list[Widget]:
        status_summary = (
            f"Status: {_status_label(task.status)} | "
            f"Acceptance: {task.acceptance_completed}/{task.acceptance_total}"
        )
        cycle_summary = _cycle_summary(task)
        if cycle_summary is not None:
            status_summary += f" | {cycle_summary}"
        follow_up_summary = _follow_up_summary(task)
        if follow_up_summary is not None:
            status_summary += f" | {follow_up_summary}"
        summary_lines = [*_source_summary_lines(task), status_summary]
        follow_up_line = _follow_up_detail_line(task)
        if follow_up_line is not None:
            summary_lines.append(follow_up_line)
        summary_lines.append(
            f"Current stage: {task.current_stage_name or 'none'} | "
            "View: live progress (press Tab for details, r for commit report)"
        )
        current_response_text = (
            task.current_llm_response_text or "No assistant response yet."
        )
        visible_progress_entries = _visible_progress_entries(task.progress_log)
        progress_text = _render_progress_log(visible_progress_entries)
        todo_text = _format_agent_todo_list(task)

        return [
            DetailPanel(
                "Issue info",
                Static(
                    task.issue_title,
                    id="detail-task-title",
                    classes="detail-heading",
                ),
                Static(
                    "\n".join(summary_lines),
                    id="detail-summary",
                    classes="detail-block",
                ),
                id="detail-progress-issue-panel",
                classes="panel progress-panel",
            ),
            DetailPanel(
                "Current LLM response",
                Static(
                    current_response_text,
                    id="detail-current-response",
                    markup=False,
                ),
                id="detail-progress-response-panel",
                classes="panel progress-panel",
            ),
            DetailPanel(
                "Agent todo list",
                Static(
                    todo_text,
                    id="detail-progress-todo",
                    markup=False,
                ),
                id="detail-progress-todo-panel",
                classes="panel progress-panel",
            ),
            DetailPanel(
                "Activity",
                DetailScrollBody(
                    Static(
                        progress_text,
                        id="detail-progress-log",
                        markup=False,
                    ),
                    id="detail-progress-activity-scroll",
                ),
                id="detail-progress-activity-panel",
                classes="panel progress-panel",
            ),
        ]

    def _report_widgets(self, task: TuiTaskState) -> list[Widget]:
        summary_lines = [
            *_source_summary_lines(task),
            f"Status: {_status_label(task.status)}",
            f"Acceptance: {task.acceptance_completed}/{task.acceptance_total}",
        ]
        cycle_summary = _cycle_summary(task)
        if cycle_summary is not None:
            summary_lines.append(cycle_summary)
        follow_up_line = _follow_up_detail_line(task)
        if follow_up_line is not None:
            summary_lines.append(follow_up_line)
        summary_lines.extend(
            [
                f"Current stage: {task.current_stage_name or 'none'}",
                "View: commit report (press r to return)",
            ]
        )
        report_sections = self._commit_report_text(task).split("\n\n")
        widgets: list[Widget] = [
            Static(
                task.issue_title,
                id="detail-task-title",
                classes="detail-heading",
            ),
            Static(
                "\n".join(summary_lines),
                id="detail-summary",
                classes="detail-block",
            ),
            Static(
                report_sections[0],
                id="detail-commit-report",
                classes="detail-block",
                markup=False,
            ),
        ]
        for index, section in enumerate(report_sections[1:], start=1):
            widgets.append(
                Static(
                    section,
                    id=f"detail-commit-entry-{index}",
                    classes="detail-block",
                    markup=False,
                )
            )
        return [
            ScrollDetailPanel("Detail & Progress", *widgets, id="detail-view-panel")
        ]

    def _build_detail_region_signature(self) -> tuple[object, ...]:
        task = self._selected_task()
        if task is None:
            return ("placeholder", self._detail_placeholder_text())

        log_signature: tuple[object, ...] = ()
        effective_view = self._effective_detail_view(task)
        commit_report_text: str | None = None
        if effective_view == PROGRESS_VIEW:
            log_signature = tuple(
                (
                    entry.timestamp,
                    entry.event_type,
                    entry.message,
                    entry.stage_name,
                )
                for entry in task.progress_log
            )
        elif effective_view == REPORT_VIEW:
            commit_report_text = self._commit_report_text(task)

        return (
            "task",
            task.issue_file,
            task.provider_issue_id,
            task.source_label,
            task.workfile_path,
            effective_view,
            task.issue_title,
            task.status,
            task.acceptance_completed,
            task.acceptance_total,
            task.current_issue_cycle,
            task.max_issue_cycles,
            task.remaining_issue_cycles,
            task.post_review_action,
            task.post_review_target_cycle,
            task.has_persisted_acceptance_state,
            task.current_stage_name,
            task.current_llm_response_text,
            tuple(
                (todo.content, todo.status, todo.priority) for todo in task.agent_todos
            ),
            tuple((item.text, item.checked) for item in task.acceptance_criteria_items),
            tuple(
                (
                    record.id,
                    record.text,
                    record.checked,
                    record.kind,
                    record.origin,
                    record.state,
                )
                for record in task.acceptance_records
            ),
            log_signature,
            commit_report_text,
            task.implementation_report_text,
            task.review_report_text,
            task.failure_category,
            task.failure_message,
            tuple(
                (
                    stage.stage_name,
                    stage.status,
                    stage.failure_category,
                    stage.failure_message,
                    tuple(stage.artifact_paths),
                )
                for stage in task.stages
            ),
        )

    def _detail_placeholder_text(self) -> str:
        state = self.state_store.state
        if state.status == "waiting" and state.current_task_index is None:
            if state.status_message:
                return f"Harness waiting.\n{state.status_message}"
            return "Harness waiting.\nNo actionable task available yet."
        if state.status == "running" and state.current_task_index is None:
            return "Harness running.\nWaiting for first task to start."
        if state.current_task_index is not None and state.tasks:
            task = state.tasks[state.current_task_index]
            return (
                f"{task.issue_title}\n"
                f"Current stage: {task.current_stage_name or 'queued'}\n"
                "Live progress panel will attach here."
            )
        if state.status == "completed":
            return "Run finished.\nCompleted task details will render here."
        return "Task details and live progress will render here once work starts."

    def _selected_task(self) -> TuiTaskState | None:
        state = self.state_store.state
        if not state.tasks:
            return None
        if (
            state.selected_task_index is not None
            and 0 <= state.selected_task_index < len(state.tasks)
        ):
            return state.tasks[state.selected_task_index]
        if state.current_task_index is not None and 0 <= state.current_task_index < len(
            state.tasks
        ):
            return state.tasks[state.current_task_index]
        return state.tasks[0]

    def _artifact_paths_for_task(self, task: TuiTaskState) -> tuple[Path, ...]:
        paths: list[Path] = []
        seen: set[Path] = set()
        for stage in task.stages:
            for path in stage.artifact_paths:
                if path in seen:
                    continue
                paths.append(path)
                seen.add(path)
        return tuple(paths)

    def _default_detail_view(self, task: TuiTaskState) -> str:
        selected_task = self._selected_task()
        if selected_task is None:
            return DETAIL_VIEW
        current_task = self._current_task()
        if current_task is None:
            return DETAIL_VIEW
        if (
            selected_task.stable_key == task.stable_key
            and current_task.stable_key == task.stable_key
            and task.status == "in_progress"
        ):
            return PROGRESS_VIEW
        return DETAIL_VIEW

    def _effective_detail_view(self, task: TuiTaskState) -> str:
        return self._detail_view_overrides.get(
            task.stable_key, self._default_detail_view(task)
        )

    def _current_task(self) -> TuiTaskState | None:
        state = self.state_store.state
        if state.current_task_index is None:
            return None
        if not 0 <= state.current_task_index < len(state.tasks):
            return None
        return state.tasks[state.current_task_index]

    def _detail_scroll_key(self) -> tuple[str, str] | None:
        task = self._selected_task()
        if task is None:
            return None
        return (task.stable_key, self._effective_detail_view(task))

    def _should_auto_follow_progress(self, detail_column: VerticalScroll) -> bool:
        return detail_column.max_scroll_y - detail_column.scroll_y <= 1

    def _commit_report_text(self, task: TuiTaskState) -> str:
        manifest_path = self.state_store.state.manifest_path
        cache_key = self._commit_report_cache_key(task, manifest_path)
        cached = self._commit_report_cache.get(cache_key)
        if cached is not None:
            return cached

        if manifest_path is None:
            text = "Commit report\nRun manifest path unavailable."
        else:
            try:
                report = load_commit_report_for_task(
                    manifest_path,
                    issue_file=task.issue_file,
                    provider_issue_id=task.provider_issue_id,
                    iteration_number=task.iteration_number,
                )
            except (OSError, ValueError, json.JSONDecodeError):
                text = "Commit report\nUnable to load commit history."
            else:
                text = format_commit_report(report)

        self._commit_report_cache = {cache_key: text}
        return text

    def _commit_report_cache_key(
        self, task: TuiTaskState, manifest_path: Path | None
    ) -> CommitReportCacheKey:
        manifest_mtime_ns: int | None = None
        execution_cwd: Path | None = None
        execution_head: str | None = None
        if manifest_path is not None:
            try:
                manifest_mtime_ns = manifest_path.stat().st_mtime_ns
            except OSError:
                manifest_mtime_ns = None
            try:
                execution_cwd, execution_head = load_commit_report_cache_state(
                    manifest_path
                )
            except (OSError, ValueError, json.JSONDecodeError):
                execution_cwd = None
                execution_head = None
        return (
            task.issue_file,
            task.provider_issue_id,
            task.iteration_number,
            manifest_path,
            manifest_mtime_ns,
            execution_cwd,
            execution_head,
        )

    def _footer_text(self) -> str:
        state = self.state_store.state
        now = _utc_now()
        total_runtime = _format_elapsed(
            _elapsed_seconds(state.started_at, state.finished_at, now)
        )
        current_task = self._current_task()
        footer_task = self._selected_task() or current_task
        current_task_runtime = _format_elapsed(
            _elapsed_seconds(
                footer_task.started_at if footer_task is not None else None,
                footer_task.finished_at if footer_task is not None else None,
                now,
            )
        )
        if (
            current_task is not None
            and footer_task is not None
            and current_task.stable_key == footer_task.stable_key
        ):
            task_usage = state.current_task_usage_totals
        else:
            task_usage = (
                footer_task.usage_totals if footer_task is not None else UsageTotals()
            )
        return (
            f"Status: {state.status} | "
            f"Tasks: {len(state.tasks)} | "
            f"Total runtime: {total_runtime} | "
            f"Task runtime: {current_task_runtime} | "
            f"Total tokens: {_format_usage_summary(state.run_usage_totals)} | "
            f"Task tokens: {_format_usage_summary(task_usage)}"
        )


def build_harness_app(
    state_store: TuiSessionStateStore | None = None,
    *,
    on_mount_callback: Callable[[JeevesHarnessApp], None] | None = None,
    on_quit_requested: Callable[[], None] | None = None,
) -> JeevesHarnessApp:
    return JeevesHarnessApp(
        state_store=state_store,
        on_mount_callback=on_mount_callback,
        on_quit_requested=on_quit_requested,
    )
