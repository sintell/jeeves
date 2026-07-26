from __future__ import annotations

from textual.app import App, ComposeResult
from textual.widgets import Static


class JeevesHarnessApp(App[None]):
    """Minimal Textual app shell for future harness screens."""

    CSS = """
    #harness-screen {
        width: 100%;
        height: 100%;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static("", id="harness-screen")


def build_harness_app() -> JeevesHarnessApp:
    return JeevesHarnessApp()
