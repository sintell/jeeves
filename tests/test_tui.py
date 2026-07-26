from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Static

from jeeves_core.terminal import LiveMessageRenderer
from jeeves_core.tui import JeevesHarnessApp, build_harness_app
from jeeves_core.tui_state import TuiLogEntry, TuiSessionStateStore, TuiTaskState


def test_tui_module_imports_cleanly() -> None:
    module = importlib.import_module("jeeves_core.tui")

    assert module.JeevesHarnessApp is JeevesHarnessApp
    assert module.build_harness_app is build_harness_app


def test_build_harness_app_renders_empty_layout_regions() -> None:
    async def run() -> None:
        app = build_harness_app()

        assert isinstance(app, JeevesHarnessApp)

        async with app.run_test(size=(120, 32)) as pilot:
            screen = app.query_one("#harness-screen")
            columns = app.query_one("#harness-columns", Horizontal)
            task_column = app.query_one("#task-column", VerticalScroll)
            detail_column = app.query_one("#detail-column", VerticalScroll)
            footer = app.query_one("#harness-footer", Static)
            empty_state = app.query_one("#task-empty-state", Static)
            detail_placeholder = app.query_one("#detail-placeholder", Static)

            assert screen.id == "harness-screen"
            assert task_column.has_class("panel")
            assert detail_column.has_class("panel")
            assert not columns.has_class("compact")
            assert str(empty_state.renderable) == (
                "No planned tasks yet.\nWaiting for planner snapshot."
            )
            assert str(detail_placeholder.renderable) == (
                "Task details and live progress will render here once work starts."
            )
            assert str(footer.renderable) == (
                "Status: idle | Tasks: 0 | Usage metrics pending"
            )
            assert pilot.app is app

    asyncio.run(run())


def test_running_state_placeholder_renders_before_first_task_starts() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            detail_placeholder = app.query_one("#detail-placeholder", Static)
            footer = app.query_one("#harness-footer", Static)

            assert str(detail_placeholder.renderable) == (
                "Harness running.\nWaiting for first task to start."
            )
            assert str(footer.renderable) == (
                "Status: running | Tasks: 0 | Usage metrics pending"
            )

    asyncio.run(run())


def test_small_terminal_switches_to_stacked_compact_layout() -> None:
    async def run() -> None:
        app = build_harness_app()

        async with app.run_test(size=(70, 20)):
            columns = app.query_one("#harness-columns", Horizontal)

            assert columns.has_class("compact")

    asyncio.run(run())


def test_planned_tasks_render_in_left_column_when_available() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            TuiTaskState(
                issue_file=Path("/tmp/issues/041.md"),
                issue_title="Build Textual two-column layout",
                source_order=0,
                acceptance_completed=2,
                acceptance_total=5,
                status="todo",
            ),
        ]

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            task_cards = [
                widget
                for widget in app.query(Static)
                if widget.has_class("task-card")
            ]

            assert len(task_cards) == 1
            assert str(task_cards[0].renderable) == (
                "Build Textual two-column layout\n"
                "Status: todo\n"
                "Acceptance: 2/5"
            )

    asyncio.run(run())


def test_mounted_layout_refreshes_when_state_store_changes() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            store.state.status = "running"
            store.state.tasks = [
                TuiTaskState(
                    issue_file=Path("/tmp/issues/041.md"),
                    issue_title="Build Textual two-column layout",
                    source_order=0,
                    acceptance_completed=3,
                    acceptance_total=5,
                    status="in_progress",
                    current_stage_name="building",
                ),
            ]
            store.state.selected_task_index = 0
            store.state.current_task_index = 0
            store.notify_changed()
            await pilot.pause()

            task_cards = [
                widget
                for widget in app.query(Static)
                if widget.has_class("task-card")
            ]
            detail_placeholder = app.query_one("#detail-placeholder", Static)
            footer = app.query_one("#harness-footer", Static)

            assert len(task_cards) == 1
            assert str(task_cards[0].renderable) == (
                "Build Textual two-column layout\n"
                "Status: in_progress\n"
                "Acceptance: 3/5"
            )
            assert str(detail_placeholder.renderable) == (
                "Build Textual two-column layout\n"
                "Current stage: building\n"
                "Live progress panel will attach here."
            )
            assert str(footer.renderable) == (
                "Status: running | Tasks: 1 | Usage metrics pending"
            )

    asyncio.run(run())


def test_log_only_store_updates_do_not_remount_task_or_detail_regions() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"
        store.state.tasks = [
            TuiTaskState(
                issue_file=Path("/tmp/issues/041.md"),
                issue_title="Build Textual two-column layout",
                source_order=0,
                acceptance_completed=3,
                acceptance_total=5,
                status="in_progress",
                current_stage_name="building",
            ),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()

            task_card = next(
                widget for widget in app.query(Static) if widget.has_class("task-card")
            )
            detail_placeholder = app.query_one("#detail-placeholder", Static)
            footer = app.query_one("#harness-footer", Static)

            store.state.tasks[0].progress_log.append(
                TuiLogEntry(
                    timestamp="2026-07-26T00:00:00Z",
                    event_type="backend_text",
                    message="step output",
                    stage_name="building",
                )
            )
            store.state.tasks[0].usage_totals.total_tokens = 99
            store.state.current_task_usage_totals.total_tokens = 99
            store.notify_changed()
            await pilot.pause()

            refreshed_task_card = next(
                widget for widget in app.query(Static) if widget.has_class("task-card")
            )
            refreshed_detail_placeholder = app.query_one("#detail-placeholder", Static)
            refreshed_footer = app.query_one("#harness-footer", Static)

            assert refreshed_task_card is task_card
            assert refreshed_detail_placeholder is detail_placeholder
            assert refreshed_footer is footer

    asyncio.run(run())


def test_plain_terminal_module_remains_usable_without_constructing_tui() -> None:
    renderer = LiveMessageRenderer()

    assert isinstance(renderer, LiveMessageRenderer)

    renderer.reset()
