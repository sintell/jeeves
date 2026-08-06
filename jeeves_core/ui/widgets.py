from __future__ import annotations

from typing import Any

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Static

from .formatting import _format_task_summary
from .state import TuiTaskState

HELP_VIEW_TITLE = "Keyboard Help"


def _schedule_below_fold_count_refresh(app: Any) -> None:
    schedule = getattr(app, "_schedule_below_fold_count_refresh", None)
    if callable(schedule):
        schedule()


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
        _schedule_below_fold_count_refresh(self.app)

    def on_click(self, event: events.Click) -> None:
        select_task = getattr(self.app, "select_task", None)
        if callable(select_task):
            select_task(self.task_index)
            self.focus()
            event.stop()


class TaskColumn(VerticalScroll):
    def on_mount(self) -> None:
        _schedule_below_fold_count_refresh(self.app)

    def on_resize(self, event: Resize) -> None:
        del event
        _schedule_below_fold_count_refresh(self.app)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        _schedule_below_fold_count_refresh(self.app)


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
