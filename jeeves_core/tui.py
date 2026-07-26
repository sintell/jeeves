from __future__ import annotations

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widgets import Static

from jeeves_core.tui_state import TuiSessionStateStore, TuiTaskState


def _format_task_summary(task: TuiTaskState) -> str:
    return (
        f"{task.issue_title}\n"
        f"Status: {task.status}\n"
        f"Acceptance: {task.acceptance_completed}/{task.acceptance_total}"
    )


class JeevesHarnessApp(App[None]):
    """Textual harness layout shell for planned tasks, progress, and footer metrics."""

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

    def compose(self) -> ComposeResult:
        state = self.state_store.state
        with Vertical(id="harness-screen"):
            with Horizontal(id="harness-columns"):
                with VerticalScroll(id="task-column", classes="panel"):
                    yield Static("Planned Tasks", classes="panel-title")
                    if state.tasks:
                        for index, task in enumerate(state.tasks):
                            classes = "task-card"
                            if index == state.selected_task_index:
                                classes += " is-selected"
                            yield Static(
                                _format_task_summary(task),
                                classes=classes,
                            )
                    else:
                        yield Static(
                            "No planned tasks yet.\nWaiting for planner snapshot.",
                            id="task-empty-state",
                            classes="placeholder",
                        )
                with VerticalScroll(id="detail-column", classes="panel"):
                    yield Static("Detail & Progress", classes="panel-title")
                    yield Static(
                        self._detail_placeholder_text(),
                        id="detail-placeholder",
                        classes="placeholder",
                    )
            yield Static(self._footer_text(), id="harness-footer")

    def on_mount(self) -> None:
        self._sync_layout_mode(self.size.width)

    def on_resize(self, event: Resize) -> None:
        self._sync_layout_mode(event.size.width)

    def _sync_layout_mode(self, width: int) -> None:
        columns = self.query_one("#harness-columns", Horizontal)
        if width < self.COMPACT_WIDTH:
            columns.add_class("compact")
            return
        columns.remove_class("compact")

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
