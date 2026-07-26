from __future__ import annotations

import asyncio
import importlib

from textual.widgets import Static

from jeeves_core.terminal import LiveMessageRenderer
from jeeves_core.tui import JeevesHarnessApp, build_harness_app


def test_tui_module_imports_cleanly() -> None:
    module = importlib.import_module("jeeves_core.tui")

    assert module.JeevesHarnessApp is JeevesHarnessApp
    assert module.build_harness_app is build_harness_app


def test_build_harness_app_renders_empty_screen() -> None:
    async def run() -> None:
        app = build_harness_app()

        assert isinstance(app, JeevesHarnessApp)

        async with app.run_test() as pilot:
            screen = app.query_one("#harness-screen", Static)

            assert screen.renderable == ""
            assert pilot.app is app

    asyncio.run(run())


def test_plain_terminal_module_remains_usable_without_constructing_tui() -> None:
    renderer = LiveMessageRenderer()

    assert isinstance(renderer, LiveMessageRenderer)

    renderer.reset()
