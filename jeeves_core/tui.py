from __future__ import annotations

from pathlib import Path

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widget import Widget
from textual.widgets import Static

from jeeves_core.tui_state import TuiSessionStateStore, TuiTaskState

STATUS_LABELS = {
    "todo": "TODO",
    "in_progress": "IN PROGRESS",
    "completed": "COMPLETED",
    "failed": "FAILED",
    "interrupted": "INTERRUPTED",
}


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status.replace("_", " ").upper())


def _format_task_summary(task: TuiTaskState) -> str:
    order_label = f"Task {task.source_order + 1}"
    if task.iteration_number is not None:
        order_label += f" | Iteration {task.iteration_number}"
    status_line = (
        f"{_status_label(task.status)} | Acceptance "
        f"{task.acceptance_completed}/{task.acceptance_total}"
    )
    return (
        f"{task.issue_title}\n"
        f"{order_label}\n"
        f"{status_line}"
    )


def _format_stage_summary(task: TuiTaskState) -> str:
    if not task.stages:
        return "Stages\nNo stages started yet."
    lines = ["Stages"]
    for stage in task.stages:
        lines.append(f"{stage.stage_name}: {_status_label(stage.status)}")
    return "\n".join(lines)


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


class TaskCard(Static):
    can_focus = True

    def __init__(self, task_index: int, task: TuiTaskState, *, classes: str) -> None:
        super().__init__(
            _format_task_summary(task),
            id=f"task-card-{task_index}",
            classes=classes,
        )
        self.task_index = task_index

    def on_click(self, event: events.Click) -> None:
        app = self.app
        if isinstance(app, JeevesHarnessApp):
            app.select_task(self.task_index)
            self.focus()
            event.stop()


class JeevesHarnessApp(App[None]):
    """Textual harness layout shell for planned tasks, progress, and footer metrics."""

    BINDINGS = [
        Binding("up", "select_previous_task", "Previous task"),
        Binding("down", "select_next_task", "Next task"),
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
        height: 100%;
        padding: 1;
        border: round $panel;
        overflow-y: auto;
        background: $boost;
    }

    #task-column {
        width: 32;
        min-width: 24;
    }

    #detail-column {
        width: 1fr;
    }

    #harness-columns.compact .panel {
        width: 100%;
        height: auto;
        min-height: 8;
    }

    .panel-title {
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

    .task-card:hover {
        background: $surface-lighten-1;
    }

    .task-card:focus {
        border: round $accent;
    }

    .task-card.is-selected {
        background: $accent 18%;
        border-left: heavy $accent;
    }

    .task-card.is-current {
        border-left: heavy $success;
    }

    .detail-block {
        width: 100%;
        margin-bottom: 1;
        padding-bottom: 1;
        border-bottom: solid $panel;
    }

    .detail-heading {
        text-style: bold;
        color: $text;
    }

    #harness-footer {
        width: 100%;
        height: auto;
        min-height: 3;
        padding: 0 1;
        border-top: heavy $panel;
        background: $surface-darken-1;
        color: $text-muted;
    }
    """

    COMPACT_WIDTH = 80

    def __init__(self, state_store: TuiSessionStateStore | None = None) -> None:
        super().__init__()
        self.state_store = state_store or TuiSessionStateStore()
        self._state_refresh_pending = False
        self._state_refresh_again = False
        self._task_region_signature: tuple[object, ...] | None = None
        self._detail_region_signature: tuple[object, ...] | None = None
        self._footer_region_signature: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="harness-screen"):
            with Horizontal(id="harness-columns"):
                with VerticalScroll(id="task-column", classes="panel"):
                    yield Static("Planned Tasks", classes="panel-title")
                    with Vertical(id="task-list"):
                        yield from self._task_widgets()
                with VerticalScroll(id="detail-column", classes="panel"):
                    yield Static("Detail & Progress", classes="panel-title")
                    with Vertical(id="detail-body"):
                        yield from self._detail_widgets()
            yield Static(self._footer_text(), id="harness-footer")

    def on_mount(self) -> None:
        self.state_store.add_listener(self._queue_state_refresh)
        self._sync_layout_mode(self.size.width)
        self._queue_state_refresh()

    def on_unmount(self) -> None:
        self.state_store.remove_listener(self._queue_state_refresh)

    def on_resize(self, event: Resize) -> None:
        self._sync_layout_mode(event.size.width)

    def action_select_next_task(self) -> None:
        self.state_store.select_next_task()

    def action_select_previous_task(self) -> None:
        self.state_store.select_previous_task()

    def select_task(self, task_index: int) -> None:
        self.state_store.select_task_by_index(task_index)

    async def refresh_from_state_store(self) -> None:
        try:
            if not self.is_attached:
                return

            task_list = self.query_one("#task-list", Vertical)
            detail_body = self.query_one("#detail-body", Vertical)
            footer = self.query_one("#harness-footer", Static)

            task_signature = self._build_task_region_signature()
            if task_signature != self._task_region_signature:
                await task_list.remove_children()
                await task_list.mount_all(self._task_widgets())
                self._task_region_signature = task_signature

            detail_signature = self._build_detail_region_signature()
            if detail_signature != self._detail_region_signature:
                await detail_body.remove_children()
                await detail_body.mount_all(self._detail_widgets())
                self._detail_region_signature = detail_signature

            footer_signature = self._footer_text()
            if footer_signature != self._footer_region_signature:
                footer.update(footer_signature)
                self._footer_region_signature = footer_signature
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
                task.issue_title,
                task.source_order,
                task.iteration_number,
                task.status,
                task.acceptance_completed,
                task.acceptance_total,
                index == state.selected_task_index,
                index == state.current_task_index,
            )
            for index, task in enumerate(state.tasks)
        )

    def _task_widgets(self) -> list[Widget]:
        state = self.state_store.state
        if not state.tasks:
            return [
                Static(
                    "No planned tasks yet.\nWaiting for planner snapshot.",
                    id="task-empty-state",
                    classes="placeholder",
                )
            ]

        widgets: list[Widget] = []
        for index, task in enumerate(state.tasks):
            classes = "task-card"
            if index == state.selected_task_index:
                classes += " is-selected"
            if index == state.current_task_index:
                classes += " is-current"
            widgets.append(TaskCard(index, task, classes=classes))
        return widgets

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

        summary_lines = [
            f"File: {task.issue_file}",
            f"Status: {_status_label(task.status)}",
            f"Acceptance: {task.acceptance_completed}/{task.acceptance_total}",
            f"Current stage: {task.current_stage_name or 'none'}",
        ]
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
        return widgets

    def _build_detail_region_signature(self) -> tuple[object, ...]:
        task = self._selected_task()
        if task is None:
            return ("placeholder", self._detail_placeholder_text())

        return (
            "task",
            task.issue_file,
            task.issue_title,
            task.status,
            task.acceptance_completed,
            task.acceptance_total,
            task.current_stage_name,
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
        if (
            state.current_task_index is not None
            and 0 <= state.current_task_index < len(state.tasks)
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

    def _footer_text(self) -> str:
        state = self.state_store.state
        return (
            f"Status: {state.status} | "
            f"Tasks: {len(state.tasks)} | "
            "Usage metrics pending"
        )


def build_harness_app(
    state_store: TuiSessionStateStore | None = None,
) -> JeevesHarnessApp:
    return JeevesHarnessApp(state_store=state_store)
