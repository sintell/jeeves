from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.dom import DOMNode
from textual.widgets import Static

from jeeves_core.core.observer import AgentTodoItem
from jeeves_core.core.reports import UsageTotals
from jeeves_core.core.terminal import LiveMessageRenderer
from jeeves_core.issues.tracker import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
)
from jeeves_core.ui.app import (
    JeevesHarnessApp,
    TaskCard,
    _elapsed_seconds,
    _format_activity_timestamp,
    _format_elapsed,
    _format_task_summary,
    build_harness_app,
)
from jeeves_core.ui.state import (
    TuiLogEntry,
    TuiSessionStateStore,
    TuiStageState,
    TuiTaskState,
)

HYDRATE_ISSUE_TITLE = "Hydrate missing TUI acceptance criteria from issue files"
HYDRATE_ISSUE_HEADING = (
    "# Issue 56: Hydrate missing TUI acceptance criteria from issue files"
)


def render_text(widget: Static) -> str:
    return str(widget.render())


def render_below_fold_count(app: JeevesHarnessApp) -> str:
    return render_text(app.query_one("#task-below-fold-count", Static))


def keybinding_help_entries(app: JeevesHarnessApp) -> dict[str, str]:
    entries: dict[str, str] = {}
    for row in app.screen.query(".keybinding-help-entry"):
        assert isinstance(row, Horizontal)
        key = render_text(row.query_one(".keybinding-help-key", Static)).strip()
        description = render_text(
            row.query_one(".keybinding-help-description", Static)
        ).strip()
        entries[key] = description
    return entries


def make_task(
    issue_number: int,
    title: str,
    *,
    issue_file: Path | None = None,
    issue_heading: str | None = None,
    source_order: int = 0,
    status: str = "todo",
    acceptance_completed: int = 0,
    acceptance_total: int = 0,
    iteration_number: int | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...] = (),
    acceptance_records: tuple[AcceptanceCriterionRecord, ...] = (),
    has_persisted_acceptance_state: bool = False,
    current_issue_cycle: int | None = None,
    max_issue_cycles: int | None = None,
    remaining_issue_cycles: int | None = None,
    post_review_action: str | None = None,
    post_review_target_cycle: int | None = None,
    current_stage_name: str | None = None,
    implementation_report_text: str | None = None,
    review_report_text: str | None = None,
    current_llm_response_text: str | None = None,
    agent_todos: tuple[AgentTodoItem, ...] = (),
    failure_category: str | None = None,
    failure_message: str | None = None,
) -> TuiTaskState:
    return TuiTaskState(
        issue_file=issue_file or Path(f"/tmp/issues/{issue_number:03d}.md"),
        issue_title=title,
        issue_heading=issue_heading,
        source_order=source_order,
        provider_issue_id=provider_issue_id,
        provider_issue_ref=provider_issue_ref,
        source_label=source_label,
        workfile_path=workfile_path,
        acceptance_criteria_items=acceptance_criteria_items,
        acceptance_records=acceptance_records,
        has_persisted_acceptance_state=has_persisted_acceptance_state,
        acceptance_completed=acceptance_completed,
        acceptance_total=acceptance_total,
        current_issue_cycle=current_issue_cycle,
        max_issue_cycles=max_issue_cycles,
        remaining_issue_cycles=remaining_issue_cycles,
        post_review_action=post_review_action,
        post_review_target_cycle=post_review_target_cycle,
        iteration_number=iteration_number,
        status=status,
        current_stage_name=current_stage_name,
        implementation_report_text=implementation_report_text,
        review_report_text=review_report_text,
        current_llm_response_text=current_llm_response_text,
        agent_todos=agent_todos,
        failure_category=failure_category,
        failure_message=failure_message,
    )


def make_acceptance_criteria_items(count: int) -> tuple[AcceptanceCriterionItem, ...]:
    return tuple(
        AcceptanceCriterionItem(
            text=f"Acceptance criterion {index}: " + "detail content " * 3,
            checked=index % 2 == 0,
        )
        for index in range(count)
    )


def make_acceptance_records(
    *records: tuple[str, bool, str, str],
) -> tuple[AcceptanceCriterionRecord, ...]:
    return tuple(
        AcceptanceCriterionRecord(
            id=f"ac-{index:04d}",
            text=text,
            checked=checked,
            kind=cast(Any, kind),
            origin=cast(Any, origin),
        )
        for index, (text, checked, kind, origin) in enumerate(records, start=1)
    )


def _git(repository_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        check=True,
        cwd=repository_root,
        text=True,
    )
    return result.stdout.strip()


def _write_commit(repository_root: Path, name: str, content: str, message: str) -> str:
    (repository_root / name).write_text(content, encoding="utf-8")
    _git(repository_root, "add", name)
    _git(repository_root, "commit", "-m", message)
    return _git(repository_root, "rev-parse", "HEAD")


def test_tui_module_imports_cleanly() -> None:
    module = importlib.import_module("jeeves_core.ui.app")

    assert module.JeevesHarnessApp is JeevesHarnessApp
    assert module.build_harness_app is build_harness_app


def test_elapsed_helpers_format_expected_runtime_values() -> None:
    now = datetime(2026, 7, 26, 12, 0, 5, tzinfo=timezone.utc)

    assert _elapsed_seconds("2026-07-26T12:00:00+00:00", None, now) == 5
    assert (
        _elapsed_seconds(
            "2026-07-26T12:00:00+00:00",
            "2026-07-26T12:01:01+00:00",
            now,
        )
        == 61
    )
    assert _elapsed_seconds(None, None, now) is None
    assert _format_elapsed(61) == "00:01:01"
    assert _format_elapsed(None) == "00:00:00"


def test_activity_timestamp_helper_formats_short_datetime() -> None:
    assert _format_activity_timestamp("2026-07-26T12:34:56Z") == "2026-07-26 12:34:56"
    assert (
        _format_activity_timestamp("2026-07-26T12:34:56+02:00") == "2026-07-26 12:34:56"
    )


def test_build_harness_app_renders_empty_layout_regions() -> None:
    async def run() -> None:
        app = build_harness_app()

        assert isinstance(app, JeevesHarnessApp)

        async with app.run_test(size=(120, 32)) as pilot:
            screen = app.query_one("#harness-screen")
            columns = app.query_one("#harness-columns", Horizontal)
            task_panel = app.query_one("#task-column-panel", Vertical)
            detail_column = app.query_one("#detail-column", Vertical)
            completed_count = app.query_one("#task-completed-count", Static)
            below_fold_count = app.query_one("#task-below-fold-count", Static)
            footer = app.query_one("#harness-footer", Static)
            empty_state = app.query_one("#task-empty-state", Static)
            detail_placeholder = app.query_one("#detail-placeholder", Static)

            assert screen.id == "harness-screen"
            assert task_panel.has_class("panel")
            assert detail_column.id == "detail-column"
            assert not columns.has_class("compact")
            assert render_text(completed_count) == "0 completed"
            assert render_text(below_fold_count) == "0 more"
            assert render_text(empty_state) == (
                "No planned tasks yet.\nWatching issue source for changes."
            )
            assert render_text(detail_placeholder) == (
                "Task details and live progress will render here once work starts."
            )
            assert render_text(footer) == (
                "Status: idle | Tasks: 0 | Total runtime: 00:00:00 | "
                "Task runtime: 00:00:00 | Total tokens: 0 (i:0 o:0 r:0 c:0/0) | "
                "Task tokens: 0 (i:0 o:0 r:0 c:0/0)"
            )
            assert pilot.app is app

    asyncio.run(run())


def test_footer_background_matches_harness_surface_without_layout_change() -> None:
    async def run() -> None:
        app = build_harness_app()

        async with app.run_test(size=(120, 32)):
            screen = app.query_one("#harness-screen", Vertical)
            footer = app.query_one("#harness-footer", Static)
            min_height = footer.styles.min_height

            assert footer.styles.background == screen.styles.background
            assert footer.styles.color != footer.styles.background
            assert min_height is not None
            assert min_height.value == 3
            assert render_text(footer) == (
                "Status: idle | Tasks: 0 | Total runtime: 00:00:00 | "
                "Task runtime: 00:00:00 | Total tokens: 0 (i:0 o:0 r:0 c:0/0) | "
                "Task tokens: 0 (i:0 o:0 r:0 c:0/0)"
            )

    asyncio.run(run())


def test_task_column_hides_scrollbars_and_keeps_scroll_behavior_in_compact_layout() -> (
    None
):
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(6100 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 10)) as pilot:
            await pilot.pause()
            columns = app.query_one("#harness-columns", Horizontal)
            task_column = app.query_one("#task-column", VerticalScroll)

            assert columns.has_class("compact")
            assert task_column.styles.scrollbar_size_vertical == 0
            assert task_column.styles.scrollbar_size_horizontal == 0
            assert task_column.max_scroll_y > 0

            starting_scroll = task_column.scroll_y
            task_column.scroll_down(animate=False)
            await pilot.pause()

            assert task_column.scroll_y > starting_scroll

            for _ in range(12):
                await pilot.press("down")
            await pilot.pause()

            selected_card = app.query_one("#task-card-12", TaskCard)
            viewport_top = task_column.scroll_y
            viewport_bottom = (
                viewport_top + task_column.scrollable_content_region.height
            )

            assert store.state.selected_task_index == 12
            assert selected_card.virtual_region_with_margin.y < viewport_bottom
            assert selected_card.virtual_region_with_margin.bottom > viewport_top

    asyncio.run(run())


def test_build_harness_app_renders_waiting_empty_state() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "waiting"
        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            empty_state = app.query_one("#task-empty-state", Static)
            detail_placeholder = app.query_one("#detail-placeholder", Static)
            footer = app.query_one("#harness-footer", Static)

            assert render_text(empty_state) == (
                "No actionable tasks right now.\nWaiting for issue source changes."
            )
            assert render_text(detail_placeholder) == (
                "Harness waiting.\nNo actionable task available yet."
            )
            assert render_text(footer).startswith("Status: waiting | Tasks: 0 |")

    asyncio.run(run())


def test_below_fold_count_is_zero_when_all_visible() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(600 + index, f"Task {index}", source_order=index)
            for index in range(3)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            assert render_below_fold_count(app) == "0 more"

    asyncio.run(run())


def test_below_fold_count_updates_after_current_pin_and_manual_scroll() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(700 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        for index in range(12):
            store.state.tasks[index].status = "completed"
        store.state.tasks[12].status = "in_progress"
        store.state.selected_task_index = 12
        store.state.current_task_index = 12

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            await pilot.pause()
            task_column = app.query_one("#task-column", VerticalScroll)

            initial_count = app._below_fold_task_count()
            assert render_below_fold_count(app) == f"{initial_count} more"
            assert initial_count > 0

            task_column.scroll_end(animate=False, immediate=True)
            await pilot.pause()

            assert render_below_fold_count(app) == "0 more"

    asyncio.run(run())


def test_below_fold_count_updates_after_keyboard_navigation_and_task_refresh() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(800 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            await pilot.pause()
            initial_count = app._below_fold_task_count()
            assert initial_count > 0

            for _ in range(12):
                await pilot.press("down")
            await pilot.pause()

            navigated_count = app._below_fold_task_count()
            assert render_below_fold_count(app) == f"{navigated_count} more"
            assert navigated_count < initial_count

            store.state.tasks = [make_task(900, "Only task", source_order=0)]
            store.state.selected_task_index = 0
            store.state.current_task_index = None
            store.notify_changed()
            await pilot.pause()

            assert render_below_fold_count(app) == "0 more"

    asyncio.run(run())


def test_below_fold_count_treats_partially_visible_cards_as_visible() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(1000 + index, f"Task {index}", source_order=index)
            for index in range(8)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            await pilot.pause()
            task_column = app.query_one("#task-column", VerticalScroll)
            task_cards = list(task_column.query(TaskCard))
            viewport_height = task_column.scrollable_content_region.height
            partial_card = task_cards[3]
            target_scroll = (
                partial_card.virtual_region_with_margin.y + 1 - viewport_height
            )

            task_column.scroll_to(y=target_scroll, animate=False, immediate=True)
            await pilot.pause()

            partial_card = app.query_one("#task-card-3", TaskCard)
            viewport_bottom = task_column.scroll_y + viewport_height
            assert partial_card.virtual_region_with_margin.y < viewport_bottom
            assert partial_card.virtual_region_with_margin.bottom > viewport_bottom
            assert render_below_fold_count(app) == f"{len(task_cards) - 4} more"

    asyncio.run(run())


def test_below_fold_count_updates_after_compact_resize() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(1100 + index, f"Task {index}", source_order=index)
            for index in range(3)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 10)) as pilot:
            columns = app.query_one("#harness-columns", Horizontal)
            await pilot.pause()

            assert columns.has_class("compact")
            compact_count = app._below_fold_task_count()
            assert compact_count > 0

            await pilot.resize_terminal(120, 20)
            await pilot.pause()

            assert not columns.has_class("compact")
            resized_count = app._below_fold_task_count()
            assert render_below_fold_count(app) == f"{resized_count} more"
            assert resized_count < compact_count

    asyncio.run(run())


def test_running_state_placeholder_renders_before_first_task_starts() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            detail_placeholder = app.query_one("#detail-placeholder", Static)
            footer = app.query_one("#harness-footer", Static)

            assert render_text(detail_placeholder) == (
                "Harness running.\nWaiting for first task to start."
            )
            assert render_text(footer) == (
                "Status: running | Tasks: 0 | Total runtime: 00:00:00 | "
                "Task runtime: 00:00:00 | Total tokens: 0 (i:0 o:0 r:0 c:0/0) | "
                "Task tokens: 0 (i:0 o:0 r:0 c:0/0)"
            )

    asyncio.run(run())


def test_small_terminal_switches_to_stacked_compact_layout() -> None:
    async def run() -> None:
        app = build_harness_app()

        async with app.run_test(size=(70, 20)):
            columns = app.query_one("#harness-columns", Horizontal)

            assert columns.has_class("compact")

    asyncio.run(run())


def test_detail_column_stays_scrollable_in_normal_layout() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            49,
            "Fix TUI main area scrolling",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        for index in range(30):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 18)) as pilot:
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.size.height < app.size.height
            assert detail_column.max_scroll_y > 0

            detail_column.scroll_home(animate=False, immediate=True, y_axis=True)
            await pilot.pause()

            detail_column.scroll_page_down(animate=False)
            await pilot.pause()

            assert detail_column.scroll_y > 0

    asyncio.run(run())


def test_planned_tasks_render_in_left_column_when_available() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                41,
                "Build Textual two-column layout",
                source_order=0,
                acceptance_completed=2,
                acceptance_total=5,
                iteration_number=3,
            ),
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            task_cards = [
                widget for widget in app.query(Static) if widget.has_class("task-card")
            ]

            assert len(task_cards) == 1
            assert render_text(task_cards[0]) == (
                "Build Textual two-column layout\n"
                "Task 1 | Iteration 3\n"
                "TODO | Acceptance 2/5"
            )
            assert app.query_one("#detail-summary", Static)

    asyncio.run(run())


def test_task_summary_uses_visible_order_label_not_source_order() -> None:
    task = make_task(
        41,
        "Visible order label",
        source_order=5,
        status="in_progress",
        acceptance_completed=2,
        acceptance_total=4,
        iteration_number=3,
    )

    assert _format_task_summary(task, 0) == (
        "Visible order label\nTask 1 | Iteration 3\nIN PROGRESS | Acceptance 2/4"
    )


def test_task_summary_includes_cycle_and_follow_up_status() -> None:
    task = make_task(
        41,
        "Visible order label",
        source_order=5,
        status="in_progress",
        acceptance_completed=1,
        acceptance_total=3,
        current_issue_cycle=2,
        max_issue_cycles=4,
    )

    assert _format_task_summary(task, 0) == (
        "Visible order label\n"
        "Task 1 | Cycle 2/4\n"
        "IN PROGRESS | Acceptance 1/3 | FOLLOW-UP"
    )


def test_task_cards_render_visible_order_for_sparse_source_orders() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "Sparse first", source_order=5),
            make_task(42, "Sparse second", source_order=6, status="in_progress"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 1

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            task_cards = [
                widget for widget in app.query(Static) if widget.has_class("task-card")
            ]

            assert [render_text(card) for card in task_cards] == [
                "Sparse first\nTask 1\nTODO | Acceptance 0/0",
                "Sparse second\nTask 2\nIN PROGRESS | Acceptance 0/0",
            ]

    asyncio.run(run())


def test_task_cards_distinguish_status_labels() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(0, "Todo", source_order=0, status="todo"),
            make_task(1, "Running", source_order=1, status="in_progress"),
            make_task(2, "Done", source_order=2, status="completed"),
            make_task(3, "Failed", source_order=3, status="failed"),
            make_task(4, "Interrupted", source_order=4, status="interrupted"),
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            task_cards = [
                widget for widget in app.query(Static) if widget.has_class("task-card")
            ]

            assert [render_text(card).splitlines()[-1] for card in task_cards] == [
                "TODO | Acceptance 0/0",
                "IN PROGRESS | Acceptance 0/0",
                "COMPLETED | Acceptance 0/0",
                "FAILED | Acceptance 0/0",
                "INTERRUPTED | Acceptance 0/0",
            ]

    asyncio.run(run())


def test_mounted_layout_refreshes_when_state_store_changes() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            store.state.status = "running"
            store.state.tasks = [
                make_task(
                    41,
                    "Build Textual two-column layout",
                    source_order=0,
                    status="in_progress",
                    acceptance_completed=3,
                    acceptance_total=5,
                    current_stage_name="building",
                ),
            ]
            store.state.selected_task_index = 0
            store.state.current_task_index = 0
            store.notify_changed()
            await pilot.pause()

            task_cards = [
                widget for widget in app.query(Static) if widget.has_class("task-card")
            ]
            completed_count = app.query_one("#task-completed-count", Static)
            detail_summary = app.query_one("#detail-summary", Static)
            footer = app.query_one("#harness-footer", Static)

            assert len(task_cards) == 1
            assert render_text(completed_count) == "0 completed"
            assert render_text(task_cards[0]) == (
                "Build Textual two-column layout\nTask 1\nIN PROGRESS | Acceptance 3/5"
            )
            assert render_text(detail_summary) == (
                "File: /tmp/issues/041.md\n"
                "Status: IN PROGRESS | Acceptance: 3/5\n"
                "Current stage: building | View: live progress "
                "(press Tab for details, r for commit report)"
            )
            assert render_text(footer) == (
                "Status: running | Tasks: 1 | Total runtime: 00:00:00 | "
                "Task runtime: 00:00:00 | Total tokens: 0 (i:0 o:0 r:0 c:0/0) | "
                "Task tokens: 0 (i:0 o:0 r:0 c:0/0)"
            )

    asyncio.run(run())


def test_completed_count_tracks_current_anchor_and_skips_non_completed_tasks() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(70, "Done 1", source_order=0, status="completed"),
            make_task(71, "Failed", source_order=1, status="failed"),
            make_task(72, "Done 2", source_order=2, status="completed"),
            make_task(73, "Interrupted", source_order=3, status="interrupted"),
            make_task(74, "Todo", source_order=4, status="todo"),
            make_task(75, "Current", source_order=5, status="in_progress"),
        ]
        store.state.selected_task_index = 5
        store.state.current_task_index = 5

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            completed_count = app.query_one("#task-completed-count", Static)
            await pilot.pause()

            assert render_text(completed_count) == "2 completed"

            task_column.scroll_end(animate=False, immediate=True)
            await pilot.pause()

            assert render_text(completed_count) == "2 completed"

    asyncio.run(run())


def test_completed_count_supports_singular_value() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(80, "Done", source_order=0, status="completed"),
            make_task(81, "Current", source_order=1, status="in_progress"),
        ]
        store.state.selected_task_index = 1
        store.state.current_task_index = 1

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            completed_count = app.query_one("#task-completed-count", Static)

            assert render_text(completed_count) == "1 completed"

    asyncio.run(run())


def test_completed_count_falls_back_to_selected_task_without_current_anchor() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(90, "Done 1", source_order=0, status="completed"),
            make_task(91, "Failed", source_order=1, status="failed"),
            make_task(92, "Done 2", source_order=2, status="completed"),
            make_task(93, "Selected", source_order=3, status="todo"),
        ]
        store.state.selected_task_index = 3
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            completed_count = app.query_one("#task-completed-count", Static)

            assert render_text(completed_count) == "2 completed"

    asyncio.run(run())


def test_completed_count_uses_visibility_anchor_on_manual_divergence() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(650 + index, f"Task {index}", source_order=index)
            for index in range(8)
        ]
        store.state.tasks[0].status = "completed"
        store.state.tasks[1].status = "completed"
        store.state.tasks[2].status = "failed"
        store.state.tasks[3].status = "completed"
        store.state.tasks[4].status = "completed"
        store.state.tasks[7].status = "in_progress"
        store.state.selected_task_index = 2
        store.state.current_task_index = 7
        store._selection_follows_current = False

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            completed_count = app.query_one("#task-completed-count", Static)

            assert render_text(completed_count) == "2 completed"
            assert app._task_list_anchor_index() == 2

    asyncio.run(run())


def test_completed_count_updates_after_execution_advances_and_task_refreshes() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(100, "Task 0", source_order=0, status="in_progress"),
            make_task(101, "Task 1", source_order=1, status="todo"),
            make_task(102, "Task 2", source_order=2, status="todo"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            completed_count = app.query_one("#task-completed-count", Static)

            assert render_text(completed_count) == "0 completed"

            store.state.tasks[0].status = "completed"
            store.state.tasks[1].status = "in_progress"
            store.state.selected_task_index = 1
            store.state.current_task_index = 1
            store.notify_changed()
            await pilot.pause()

            assert render_text(completed_count) == "1 completed"

            store.state.tasks = [
                make_task(110, "Done 1", source_order=0, status="completed"),
                make_task(111, "Done 2", source_order=1, status="completed"),
                make_task(112, "Selected", source_order=2, status="todo"),
            ]
            store.state.selected_task_index = 2
            store.state.current_task_index = None
            store.notify_changed()
            await pilot.pause()

            assert render_text(completed_count) == "2 completed"

    asyncio.run(run())


def test_detail_view_renders_acceptance_criteria_block() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                48,
                "Render acceptance criteria in TUI details",
                source_order=0,
                status="completed",
                acceptance_completed=1,
                acceptance_total=2,
            )
        ]
        store.state.tasks[0].acceptance_criteria_items = (
            AcceptanceCriterionItem(
                text="Planned task snapshots include acceptance items",
                checked=True,
            ),
            AcceptanceCriterionItem(
                text="The TUI details view renders a dedicated block",
                checked=False,
            ),
        )
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            acceptance_block = app.query_one("#detail-acceptance-criteria", Static)

            assert render_text(acceptance_block) == (
                "Acceptance criteria\n"
                "[x] Planned task snapshots include acceptance items\n"
                "[ ] The TUI details view renders a dedicated block"
            )

    asyncio.run(run())


def test_detail_view_prefers_persisted_acceptance_records_and_cycle_summary() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                110,
                "Render persisted acceptance state",
                source_order=0,
                status="in_progress",
                acceptance_completed=1,
                acceptance_total=2,
                acceptance_criteria_items=(
                    AcceptanceCriterionItem(
                        text="Markdown fallback item", checked=False
                    ),
                ),
                acceptance_records=make_acceptance_records(
                    (
                        "Persisted implementation item",
                        True,
                        "implementation",
                        "model_update",
                    ),
                    ("Persisted follow-up item", False, "review_note", "model_update"),
                ),
                has_persisted_acceptance_state=True,
                current_issue_cycle=2,
                max_issue_cycles=3,
            )
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = None

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            detail_summary = app.query_one("#detail-summary", Static)
            acceptance_block = app.query_one("#detail-acceptance-criteria", Static)

            assert render_text(detail_summary) == (
                "File: /tmp/issues/110.md\n"
                "Status: IN PROGRESS\n"
                "Acceptance: 1/2\n"
                "Cycle 2/3\n"
                "Follow-up cycle: unresolved acceptance criteria remained after "
                "review (1 open).\n"
                "Current stage: none\n"
                "View: details (press Tab for progress, r for commit report)"
            )
            assert render_text(acceptance_block) == (
                "Acceptance criteria\n"
                "[x] Persisted implementation item\n"
                "[ ] [Review note] Persisted follow-up item"
            )

    asyncio.run(run())


def test_detail_view_renders_hydrated_acceptance_criteria_from_issue_file(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "056.md"
    issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Reload checked acceptance item\n"
        "  - [ ] Reload unchecked acceptance item\n",
        encoding="utf-8",
    )

    async def run() -> None:
        store = TuiSessionStateStore()
        store.hydrate_from_manifest(
            manifest_data={
                "run_id": "run-123",
                "status": "running",
                "selected_issues": [
                    {
                        "issue_file": str(issue_file),
                        "issue_title": HYDRATE_ISSUE_TITLE,
                        "issue_heading": HYDRATE_ISSUE_HEADING,
                        "iteration_number": 1,
                        "current_state": "review_done",
                        "status_history": [
                            {"recorded_at": "2026-07-26T12:00:01+00:00"},
                            {"recorded_at": "2026-07-26T12:00:10+00:00"},
                        ],
                        "stages": [],
                    }
                ],
            },
            artifact_dir=tmp_path / "artifacts",
        )

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            acceptance_block = app.query_one("#detail-acceptance-criteria", Static)

            assert render_text(acceptance_block) == (
                "Acceptance criteria\n"
                "[x] Reload checked acceptance item\n"
                "[ ] Reload unchecked acceptance item"
            )

    asyncio.run(run())


def test_detail_view_renders_source_and_workfile_for_provider_task() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                94,
                "Remote provider issue",
                status="completed",
                provider_issue_id="github:acme/widgets#94",
                provider_issue_ref="acme/widgets#94",
                source_label="GitHub acme/widgets#94",
                workfile_path=Path("/tmp/artifacts/workfiles/github-94.md"),
            )
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            detail_summary = app.query_one("#detail-summary", Static)

            assert render_text(detail_summary) == (
                "Source: GitHub acme/widgets#94\n"
                "Workfile: /tmp/artifacts/workfiles/github-94.md\n"
                "Status: COMPLETED\n"
                "Acceptance: 0/0\n"
                "Current stage: none\n"
                "View: details (press Tab for progress, r for commit report)"
            )

    asyncio.run(run())


def test_acceptance_refresh_updates_task_card_and_detail_view_together() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"
        task = make_task(
            57,
            "Refresh TUI acceptance criteria with stable issue identity",
            source_order=0,
            status="completed",
            acceptance_completed=0,
            acceptance_total=1,
        )
        task.acceptance_criteria_items = (
            AcceptanceCriterionItem(text="Old acceptance item", checked=False),
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            task.acceptance_completed = 1
            task.acceptance_total = 2
            task.acceptance_criteria_items = (
                AcceptanceCriterionItem(text="Fresh acceptance item", checked=True),
                AcceptanceCriterionItem(text="Pending acceptance item", checked=False),
            )
            store.notify_changed()
            await pilot.pause()

            task_card = app.query_one("#task-card-0", Static)
            detail_summary = app.query_one("#detail-summary", Static)
            acceptance_block = app.query_one("#detail-acceptance-criteria", Static)

            assert "Acceptance 1/2" in render_text(task_card)
            assert "Acceptance: 1/2" in render_text(detail_summary)
            assert render_text(acceptance_block) == (
                "Acceptance criteria\n"
                "[x] Fresh acceptance item\n"
                "[ ] Pending acceptance item"
            )

    asyncio.run(run())


def test_footer_shows_runtime_and_token_totals_for_current_task(
    monkeypatch,
) -> None:
    now = datetime(2026, 7, 26, 12, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr("jeeves_core.ui.app._utc_now", lambda: now)

    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"
        store.state.started_at = "2026-07-26T12:00:00+00:00"
        store.state.run_usage_totals = UsageTotals(
            input_tokens=11,
            output_tokens=6,
            reasoning_tokens=1,
            total_tokens=17,
            cache_read_tokens=2,
            cache_write_tokens=3,
        )
        store.state.current_task_usage_totals = UsageTotals(
            input_tokens=4,
            output_tokens=2,
            reasoning_tokens=1,
            total_tokens=7,
            cache_read_tokens=1,
            cache_write_tokens=0,
        )
        store.state.tasks = [
            make_task(
                44,
                "Add dynamic TUI footer metrics",
                status="in_progress",
            )
        ]
        store.state.tasks[0].started_at = "2026-07-26T12:00:04+00:00"
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            footer = app.query_one("#harness-footer", Static)

            assert render_text(footer) == (
                "Status: running | Tasks: 1 | Total runtime: 00:00:10 | "
                "Task runtime: 00:00:06 | Total tokens: 17 (i:11 o:6 r:1 c:2/3) | "
                "Task tokens: 7 (i:4 o:2 r:1 c:1/0)"
            )

    asyncio.run(run())


def test_footer_keeps_last_task_runtime_after_completion_until_next_task(
    monkeypatch,
) -> None:
    current_time = datetime(2026, 7, 26, 12, 0, 10, tzinfo=timezone.utc)

    def fake_now() -> datetime:
        return current_time

    monkeypatch.setattr("jeeves_core.ui.app._utc_now", fake_now)

    async def run() -> None:
        nonlocal current_time
        store = TuiSessionStateStore()
        store.state.status = "completed"
        store.state.started_at = "2026-07-26T12:00:00+00:00"
        store.state.finished_at = "2026-07-26T12:00:10+00:00"
        store.state.run_usage_totals = UsageTotals(total_tokens=9)
        first_task = make_task(44, "First task", status="completed")
        first_task.started_at = "2026-07-26T12:00:02+00:00"
        first_task.finished_at = "2026-07-26T12:00:05+00:00"
        first_task.usage_totals = UsageTotals(total_tokens=9)
        store.state.current_task_usage_totals = UsageTotals(total_tokens=9)
        store.state.tasks = [first_task, make_task(45, "Second task", source_order=1)]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            footer = app.query_one("#harness-footer", Static)
            assert "Task runtime: 00:00:03" in render_text(footer)

            store.state.status = "running"
            current_time = current_time + timedelta(seconds=2)
            store.state.current_task_index = 1
            store.state.selected_task_index = 1
            store.state.current_task_usage_totals = UsageTotals()
            store.state.tasks[1].status = "in_progress"
            store.state.tasks[1].started_at = "2026-07-26T12:00:12+00:00"
            store.notify_changed()
            await pilot.pause()

            footer = app.query_one("#harness-footer", Static)
            assert "Task runtime: 00:00:00" in render_text(footer)
            assert "Task tokens: 0 (i:0 o:0 r:0 c:0/0)" in render_text(footer)

    asyncio.run(run())


def test_footer_shows_selected_completed_task_metrics(monkeypatch) -> None:
    now = datetime(2026, 7, 26, 12, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr("jeeves_core.ui.app._utc_now", lambda: now)

    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "completed"
        store.state.started_at = "2026-07-26T12:00:00+00:00"
        store.state.finished_at = "2026-07-26T12:00:10+00:00"
        store.state.run_usage_totals = UsageTotals(total_tokens=16)

        first_task = make_task(44, "First task", source_order=0, status="completed")
        first_task.started_at = "2026-07-26T12:00:01+00:00"
        first_task.finished_at = "2026-07-26T12:00:05+00:00"
        first_task.usage_totals = UsageTotals(total_tokens=9)

        second_task = make_task(45, "Second task", source_order=1, status="completed")
        second_task.started_at = "2026-07-26T12:00:03+00:00"
        second_task.finished_at = "2026-07-26T12:00:09+00:00"
        second_task.usage_totals = UsageTotals(total_tokens=7)

        store.state.tasks = [first_task, second_task]
        store.state.current_task_index = 0
        store.state.selected_task_index = 1
        store.state.current_task_usage_totals = UsageTotals(total_tokens=9)

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            footer = app.query_one("#harness-footer", Static)

            assert "Task runtime: 00:00:06" in render_text(footer)
            assert "Task tokens: 7 (i:0 o:0 r:0 c:0/0)" in render_text(footer)

    asyncio.run(run())


def test_same_file_selected_task_does_not_default_to_current_task_progress() -> None:
    shared_issue_file = Path("/tmp/issues/048.md")
    current_task = make_task(
        48,
        "First section",
        issue_file=shared_issue_file,
        issue_heading="# Issue 48: First section",
        status="in_progress",
        current_stage_name="implementation",
    )
    selected_task = make_task(
        49,
        "Second section",
        issue_file=shared_issue_file,
        issue_heading="# Issue 49: Second section",
        source_order=1,
        status="todo",
    )
    store = TuiSessionStateStore()
    store.state.tasks = [current_task, selected_task]
    store.state.current_task_index = 0
    store.state.selected_task_index = 1

    app = build_harness_app(store)

    assert app._default_detail_view(selected_task) == "detail"
    assert app._default_detail_view(current_task) == "detail"


def test_footer_same_file_selected_task_uses_selected_identity_not_current(
    monkeypatch,
) -> None:
    now = datetime(2026, 7, 26, 12, 0, 10, tzinfo=timezone.utc)
    monkeypatch.setattr("jeeves_core.ui.app._utc_now", lambda: now)
    shared_issue_file = Path("/tmp/issues/048.md")

    current_task = make_task(
        48,
        "First section",
        issue_file=shared_issue_file,
        issue_heading="# Issue 48: First section",
        status="in_progress",
    )
    current_task.started_at = "2026-07-26T12:00:04+00:00"
    current_task.usage_totals = UsageTotals(total_tokens=3)
    selected_task = make_task(
        49,
        "Second section",
        issue_file=shared_issue_file,
        issue_heading="# Issue 49: Second section",
        source_order=1,
        status="completed",
    )
    selected_task.started_at = "2026-07-26T12:00:01+00:00"
    selected_task.finished_at = "2026-07-26T12:00:09+00:00"
    selected_task.usage_totals = UsageTotals(total_tokens=7)

    store = TuiSessionStateStore()
    store.state.status = "running"
    store.state.started_at = "2026-07-26T12:00:00+00:00"
    store.state.run_usage_totals = UsageTotals(total_tokens=10)
    store.state.current_task_usage_totals = UsageTotals(total_tokens=3)
    store.state.tasks = [current_task, selected_task]
    store.state.current_task_index = 0
    store.state.selected_task_index = 1

    app = build_harness_app(store)

    assert "Task tokens: 7 (i:0 o:0 r:0 c:0/0)" in app._footer_text()


def test_footer_timer_refreshes_without_backend_events(monkeypatch) -> None:
    current_time = datetime(2026, 7, 26, 12, 0, 1, tzinfo=timezone.utc)

    def fake_now() -> datetime:
        return current_time

    monkeypatch.setattr("jeeves_core.ui.app._utc_now", fake_now)

    async def run() -> None:
        nonlocal current_time
        store = TuiSessionStateStore()
        store.state.status = "running"
        store.state.started_at = "2026-07-26T12:00:00+00:00"

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            footer = app.query_one("#harness-footer", Static)
            assert "Total runtime: 00:00:01" in render_text(footer)

            current_time = current_time + timedelta(seconds=1)
            await pilot.pause(1.1)

            footer = app.query_one("#harness-footer", Static)
            assert "Total runtime: 00:00:02" in render_text(footer)

    asyncio.run(run())


def test_log_only_store_updates_do_not_remount_task_or_detail_regions() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"
        store.state.tasks = [
            make_task(
                41,
                "Build Textual two-column layout",
                source_order=0,
                status="in_progress",
                acceptance_completed=3,
                acceptance_total=5,
                current_stage_name="building",
            ),
            make_task(
                42,
                "Queued detail task",
                source_order=1,
                status="todo",
                acceptance_completed=1,
                acceptance_total=2,
            ),
        ]
        store.state.selected_task_index = 1
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()

            task_card = next(
                widget for widget in app.query(Static) if widget.has_class("task-card")
            )
            detail_summary = app.query_one("#detail-summary", Static)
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
            refreshed_detail_summary = app.query_one("#detail-summary", Static)
            refreshed_footer = app.query_one("#harness-footer", Static)

            assert refreshed_task_card is task_card
            assert refreshed_detail_summary is detail_summary
            assert refreshed_footer is footer

    asyncio.run(run())


def test_current_task_gets_current_highlight_when_execution_advances() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "First", source_order=0, status="in_progress"),
            make_task(42, "Second", source_order=1, status="todo"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            first_card = app.query_one("#task-card-0", Static)
            second_card = app.query_one("#task-card-1", Static)
            assert first_card.has_class("is-current")
            assert not second_card.has_class("is-current")

            store.state.current_task_index = 1
            store.state.selected_task_index = 1
            store.state.tasks[0].status = "completed"
            store.state.tasks[1].status = "in_progress"
            store.notify_changed()
            await pilot.pause()

            first_card = app.query_one("#task-card-0", Static)
            second_card = app.query_one("#task-card-1", Static)
            assert not first_card.has_class("is-current")
            assert second_card.has_class("is-current")

    asyncio.run(run())


def test_completed_task_cards_get_muted_class_without_affecting_other_states() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "Done", source_order=0, status="completed"),
            make_task(42, "Current", source_order=1, status="in_progress"),
            make_task(43, "Failed", source_order=2, status="failed"),
            make_task(44, "Interrupted", source_order=3, status="interrupted"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 1

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            completed_card = app.query_one("#task-card-0", Static)
            current_card = app.query_one("#task-card-1", Static)
            failed_card = app.query_one("#task-card-2", Static)
            interrupted_card = app.query_one("#task-card-3", Static)

            assert completed_card.has_class("is-completed")
            assert completed_card.has_class("is-selected")
            assert not completed_card.has_class("is-current")

            assert current_card.has_class("is-current")
            assert not current_card.has_class("is-completed")

            assert not failed_card.has_class("is-completed")
            assert not interrupted_card.has_class("is-completed")

    asyncio.run(run())


def test_completed_task_cards_keep_completed_class_in_compact_layout() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "Done", source_order=0, status="completed"),
            make_task(42, "Current", source_order=1, status="in_progress"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 1

        app = build_harness_app(store)

        async with app.run_test(size=(70, 20)):
            columns = app.query_one("#harness-columns", Horizontal)
            completed_card = app.query_one("#task-card-0", Static)
            current_card = app.query_one("#task-card-1", Static)

            assert columns.has_class("compact")
            assert completed_card.has_class("is-completed")
            assert completed_card.has_class("is-selected")
            assert current_card.has_class("is-current")

    asyncio.run(run())


def test_detail_column_stays_scrollable_in_compact_layout() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            49,
            "Fix TUI main area scrolling",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        for index in range(30):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 18)) as pilot:
            await pilot.pause()
            columns = app.query_one("#harness-columns", Horizontal)
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert columns.has_class("compact")
            assert detail_column.size.height < app.size.height
            assert detail_column.max_scroll_y > 0

            detail_column.scroll_page_down(animate=False)
            await pilot.pause()

            assert detail_column.scroll_y > 0

    asyncio.run(run())


def test_detail_view_hides_scrollbars_in_normal_and_compact_layout() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            77,
            "Hide TUI detail progress scrollbars",
            source_order=0,
            status="completed",
            acceptance_completed=20,
            acceptance_total=40,
            implementation_report_text="\n".join(
                f"Implementation line {index}" for index in range(20)
            ),
            review_report_text="\n".join(f"Review line {index}" for index in range(12)),
        )
        task.acceptance_criteria_items = make_acceptance_criteria_items(40)
        store.state.tasks = [task]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            await pilot.pause()
            columns = app.query_one("#harness-columns", Horizontal)
            detail_column = app.query_one("#detail-view-panel", VerticalScroll)

            assert not columns.has_class("compact")
            assert detail_column.styles.scrollbar_size_vertical == 0
            assert detail_column.styles.scrollbar_size_horizontal == 0
            assert detail_column.max_scroll_y > 0

            await pilot.press("end")
            await pilot.pause()

            assert detail_column.scroll_y == detail_column.max_scroll_y

            await pilot.press("pageup")
            await pilot.pause()

            assert detail_column.scroll_y < detail_column.max_scroll_y

            await pilot.press("home")
            await pilot.pause()

            assert detail_column.scroll_y == 0

            await pilot.resize_terminal(70, 12)
            await pilot.pause()
            columns = app.query_one("#harness-columns", Horizontal)
            detail_column = app.query_one("#detail-view-panel", VerticalScroll)

            assert columns.has_class("compact")
            assert detail_column.styles.scrollbar_size_vertical == 0
            assert detail_column.styles.scrollbar_size_horizontal == 0
            assert detail_column.max_scroll_y > 0

    asyncio.run(run())


def test_completed_task_card_styles_keep_selected_and_current_priority() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "Selected done", source_order=0, status="completed"),
            make_task(42, "Muted done", source_order=1, status="completed"),
            make_task(43, "Normal", source_order=2, status="pending"),
            make_task(44, "Current", source_order=3, status="in_progress"),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 3

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)):
            selected_completed = app.query_one("#task-card-0", Static)
            muted_completed = app.query_one("#task-card-1", Static)
            normal_card = app.query_one("#task-card-2", Static)
            current_card = app.query_one("#task-card-3", Static)

            assert muted_completed.styles.background == normal_card.styles.background
            assert selected_completed.styles.color != muted_completed.styles.color
            assert (
                selected_completed.styles.background
                != muted_completed.styles.background
            )
            assert current_card.styles.color != muted_completed.styles.color
            assert current_card.styles.background == normal_card.styles.background
            assert current_card.styles.border_left != muted_completed.styles.border_left

    asyncio.run(run())


def test_completed_task_card_background_matches_normal_card_in_compact_layout() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "Done", source_order=0, status="completed"),
            make_task(42, "Normal", source_order=1, status="pending"),
        ]
        store.state.selected_task_index = None

        app = build_harness_app(store)

        async with app.run_test(size=(70, 20)):
            columns = app.query_one("#harness-columns", Horizontal)
            completed_card = app.query_one("#task-card-0", Static)
            normal_card = app.query_one("#task-card-1", Static)

            assert columns.has_class("compact")
            assert completed_card.styles.background == normal_card.styles.background
            assert completed_card.styles.color != normal_card.styles.color
            assert completed_card.styles.border_left != normal_card.styles.border_left

    asyncio.run(run())


def test_keyboard_navigation_changes_selected_task_detail() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                41,
                "First task",
                source_order=0,
                acceptance_completed=1,
                acceptance_total=3,
            ),
            make_task(
                42,
                "Second task",
                source_order=1,
                acceptance_completed=2,
                acceptance_total=5,
            ),
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            assert (
                render_text(app.query_one("#detail-task-title", Static)) == "First task"
            )

            await pilot.press("down")

            assert (
                render_text(app.query_one("#detail-task-title", Static))
                == "Second task"
            )
            assert app.query_one("#task-card-1", Static).has_class("is-selected")

            await pilot.press("up")

            assert (
                render_text(app.query_one("#detail-task-title", Static)) == "First task"
            )
            assert app.query_one("#task-card-0", Static).has_class("is-selected")

    asyncio.run(run())


def test_c_key_returns_selection_to_current_task_and_progress_view() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                41,
                "Current task",
                source_order=0,
                status="in_progress",
                current_stage_name="implementation",
                current_llm_response_text="Current response",
            ),
            make_task(
                42,
                "Other task",
                source_order=1,
                acceptance_completed=2,
                acceptance_total=5,
            ),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.press("down")
            await pilot.pause()

            assert (
                render_text(app.query_one("#detail-task-title", Static)) == "Other task"
            )
            assert store._selection_follows_current is False

            await pilot.press("c")
            await pilot.pause()

            detail_title = app.query_one("#detail-task-title", Static)
            detail_summary = app.query_one("#detail-summary", Static)
            current_response = app.query_one("#detail-current-response", Static)

            assert render_text(detail_title) == "Current task"
            assert "View: live progress" in render_text(detail_summary)
            assert "Current response" in render_text(current_response)
            assert app.query_one("#task-card-0", Static).has_class("is-selected")
            assert store.state.selected_task_index == 0
            assert store._selection_follows_current is True

    asyncio.run(run())


def test_c_key_is_noop_without_valid_current_task() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "First task", source_order=0),
            make_task(42, "Second task", source_order=1),
        ]
        store.state.selected_task_index = 1
        store.state.current_task_index = None

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.press("c")
            await pilot.pause()

            assert (
                render_text(app.query_one("#detail-task-title", Static))
                == "Second task"
            )
            assert store.state.selected_task_index == 1

            store.state.current_task_index = 5
            await pilot.press("c")
            await pilot.pause()

            assert (
                render_text(app.query_one("#detail-task-title", Static))
                == "Second task"
            )
            assert store.state.selected_task_index == 1

    asyncio.run(run())


def test_task_list_stays_scrollable_and_scrolls_selected_card_into_view(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(100 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[tuple[str | None, bool | None, bool | None]] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (widget.id, kwargs.get("animate"), kwargs.get("immediate"))
                )

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            await pilot.pause()
            scroll_calls.clear()

            assert isinstance(task_column, VerticalScroll)
            assert len(app.query(".task-card")) == 20

            for _ in range(12):
                await pilot.press("down")
            await pilot.pause()

            assert store.state.selected_task_index == 12
            assert scroll_calls[-1] == ("task-card-12", False, True)

            for _ in range(12):
                await pilot.press("up")
            await pilot.pause()

            assert store.state.selected_task_index == 0
            assert scroll_calls[-1] == ("task-card-0", False, True)

    asyncio.run(run())


def test_task_list_scroll_helper_is_noop_without_selected_mounted_card(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        app = build_harness_app(store)

        async with app.run_test(size=(80, 20)):
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[str | None] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(widget.id)

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            app._scroll_selected_task_card_into_view()

            store.state.tasks = [make_task(41, "Only task")]
            store.state.selected_task_index = None
            app._scroll_selected_task_card_into_view()

            store.state.selected_task_index = 3
            app._scroll_selected_task_card_into_view()

            assert scroll_calls == []

    asyncio.run(run())


def test_current_task_pin_helper_is_noop_without_valid_mounted_current_card(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        app = build_harness_app(store)

        async with app.run_test(size=(80, 20)):
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[str | None] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(widget.id)

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            assert app._pin_current_task_card_to_top() is False

            store.state.tasks = [make_task(41, "Only task", status="in_progress")]
            store.state.selected_task_index = 0
            store.state.current_task_index = None
            assert app._pin_current_task_card_to_top() is False

            store.state.current_task_index = 3
            assert app._pin_current_task_card_to_top() is False

            store.state.current_task_index = 0

            original_query_one = app.query_one

            def fake_query_one(selector, *args):
                if selector == "#task-card-0":
                    raise NoMatches("missing task card")
                return original_query_one(selector, *args)

            monkeypatch.setattr(app, "query_one", fake_query_one)

            assert app._pin_current_task_card_to_top() is False
            assert scroll_calls == []

    asyncio.run(run())


def test_mouse_click_selects_task_card() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "First task", source_order=0),
            make_task(42, "Second task", source_order=1),
        ]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.click("#task-card-1", offset=(1, 1))

            assert (
                render_text(app.query_one("#detail-task-title", Static))
                == "Second task"
            )
            assert app.query_one("#task-card-1", Static).has_class("is-selected")

    asyncio.run(run())


def test_execution_auto_follow_pins_new_current_task_card_to_top(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(200 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.tasks[0].status = "in_progress"
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[
                tuple[str | None, bool | None, bool | None, bool | None]
            ] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (
                        widget.id,
                        kwargs.get("animate"),
                        kwargs.get("immediate"),
                        kwargs.get("top"),
                    )
                )

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            await pilot.pause()
            scroll_calls.clear()

            for index in range(12):
                store.state.tasks[index].status = "completed"
            store.state.tasks[12].status = "in_progress"
            store.state.current_task_index = 12
            store.state.selected_task_index = 12
            store.notify_changed()
            await pilot.pause()

            assert scroll_calls[-1] == ("task-card-12", False, True, True)
            assert app.query_one("#task-card-0", Static).has_class("is-completed")
            assert app.query_one("#task-card-12", Static).has_class("is-current")

    asyncio.run(run())


def test_initial_render_pins_current_task_and_keeps_completed_cards_reachable(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(300 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        for index in range(12):
            store.state.tasks[index].status = "completed"
        store.state.tasks[12].status = "in_progress"
        store.state.selected_task_index = 12
        store.state.current_task_index = 12

        app = build_harness_app(store)

        original_scroll_to_widget = VerticalScroll.scroll_to_widget
        scroll_calls: list[
            tuple[str | None, bool | None, bool | None, bool | None]
        ] = []

        def spy_scroll_to_widget(self, widget, *args, **kwargs):
            scroll_calls.append(
                (
                    widget.id,
                    kwargs.get("animate"),
                    kwargs.get("immediate"),
                    kwargs.get("top"),
                )
            )
            return original_scroll_to_widget(self, widget, *args, **kwargs)

        monkeypatch.setattr(VerticalScroll, "scroll_to_widget", spy_scroll_to_widget)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            await pilot.pause()

            assert ("task-card-12", False, True, True) in scroll_calls
            assert app.query_one("#task-card-0", Static).has_class("is-completed")

            task_column.scroll_to_widget(
                app.query_one("#task-card-0", Static),
                animate=False,
                immediate=True,
                top=True,
            )
            await pilot.pause()

            assert scroll_calls[-1] == ("task-card-0", False, True, True)
            assert app.query_one("#task-card-0", Static).has_class("is-completed")

    asyncio.run(run())


def test_auto_follow_falls_back_to_selected_visibility_for_non_running_current_task(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(400 + index, f"Task {index}", source_order=index)
            for index in range(5)
        ]
        store.state.tasks[3].status = "completed"
        store.state.selected_task_index = 3
        store.state.current_task_index = 3

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)):
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[
                tuple[str | None, bool | None, bool | None, bool | None]
            ] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (
                        widget.id,
                        kwargs.get("animate"),
                        kwargs.get("immediate"),
                        kwargs.get("top"),
                    )
                )

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            app._auto_follow_task_list()

            assert scroll_calls == [("task-card-3", False, True, None)]

    asyncio.run(run())


def test_c_key_reenables_current_task_pin_after_manual_selection(monkeypatch) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(500 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.tasks[12].status = "in_progress"
        store.state.selected_task_index = 12
        store.state.current_task_index = 12

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[
                tuple[str | None, bool | None, bool | None, bool | None]
            ] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (
                        widget.id,
                        kwargs.get("animate"),
                        kwargs.get("immediate"),
                        kwargs.get("top"),
                    )
                )

            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)
            scroll_calls.clear()

            await pilot.press("up")
            await pilot.pause()
            assert store._selection_follows_current is False
            assert scroll_calls[-1] == ("task-card-11", False, True, None)

            await pilot.press("c")
            await pilot.pause()

            assert store._selection_follows_current is True
            assert scroll_calls[-1] == ("task-card-12", False, True, True)

    asyncio.run(run())


def test_c_key_repins_current_task_without_task_list_remount(monkeypatch) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(550 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        store.state.tasks[12].status = "in_progress"
        store.state.selected_task_index = 12
        store.state.current_task_index = 12

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            task_column = app.query_one("#task-column", VerticalScroll)
            scroll_calls: list[
                tuple[str | None, bool | None, bool | None, bool | None]
            ] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (
                        widget.id,
                        kwargs.get("animate"),
                        kwargs.get("immediate"),
                        kwargs.get("top"),
                    )
                )

            await pilot.pause()
            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)
            scroll_calls.clear()

            store._selection_follows_current = False
            app.action_select_current_task()
            await pilot.pause()

            assert store._selection_follows_current is True
            assert scroll_calls == [("task-card-12", False, True, True)]

    asyncio.run(run())


def test_current_task_pin_keeps_task_column_scrollable_in_compact_layout(
    monkeypatch,
) -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(600 + index, f"Task {index}", source_order=index)
            for index in range(20)
        ]
        for index in range(10):
            store.state.tasks[index].status = "completed"
        store.state.tasks[10].status = "in_progress"
        store.state.selected_task_index = 10
        store.state.current_task_index = 10

        app = build_harness_app(store)

        async with app.run_test(size=(70, 12)) as pilot:
            columns = app.query_one("#harness-columns", Horizontal)
            completed_count = app.query_one("#task-completed-count", Static)
            task_column = app.query_one("#task-column", VerticalScroll)
            original_scroll_to_widget = task_column.scroll_to_widget
            scroll_calls: list[
                tuple[str | None, bool | None, bool | None, bool | None]
            ] = []

            def spy_scroll_to_widget(widget, *args, **kwargs):
                scroll_calls.append(
                    (
                        widget.id,
                        kwargs.get("animate"),
                        kwargs.get("immediate"),
                        kwargs.get("top"),
                    )
                )
                return original_scroll_to_widget(widget, *args, **kwargs)

            await pilot.pause()
            monkeypatch.setattr(task_column, "scroll_to_widget", spy_scroll_to_widget)

            task_column.scroll_to(
                y=task_column.max_scroll_y,
                animate=False,
                immediate=True,
            )
            await pilot.pause()
            scroll_calls.clear()

            app._auto_follow_task_list()
            await pilot.pause()

            current_card = app.query_one("#task-card-10", TaskCard)
            viewport_top = task_column.scroll_y
            viewport_bottom = (
                viewport_top + task_column.scrollable_content_region.height
            )

            assert columns.has_class("compact")
            assert render_text(completed_count) == "10 completed"
            assert task_column.max_scroll_y > 0
            assert scroll_calls == [("task-card-10", False, True, True)]
            assert current_card.virtual_region_with_margin.y < viewport_bottom
            assert current_card.virtual_region_with_margin.bottom > viewport_top

    asyncio.run(run())


def test_boundary_navigation_and_reclick_keep_auto_follow_enabled() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(41, "First task", source_order=0, status="in_progress"),
            make_task(42, "Second task", source_order=1),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.press("up")
            assert store._selection_follows_current is True

            await pilot.click("#task-card-0", offset=(1, 1))
            assert store._selection_follows_current is True

    asyncio.run(run())


def test_completed_task_detail_shows_reports_and_failure_artifacts() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        completed = make_task(
            41,
            "Long completed task title " * 4,
            source_order=0,
            status="completed",
            acceptance_completed=5,
            acceptance_total=5,
            implementation_report_text=(
                "Implemented issue: Example\nQuality gates: pytest"
            ),
            review_report_text="Reviewed issue: Example\nFindings: none",
        )
        completed.stages.append(
            TuiStageState(
                stage_name="implementation",
                status="completed",
                artifact_paths=(Path("/tmp/artifacts/implementation.txt"),),
            )
        )
        failed = make_task(
            42,
            "Failed task",
            source_order=1,
            status="failed",
            failure_category="agent_error",
            failure_message="backend exited non-zero",
        )
        failed.stages.append(
            TuiStageState(
                stage_name="review",
                status="failed",
                artifact_paths=(Path("/tmp/artifacts/review.txt"),),
            )
        )
        store.state.tasks = [completed, failed]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 20)) as pilot:
            detail_column = app.query_one("#detail-view-panel", VerticalScroll)
            implementation_report = app.query_one(
                "#detail-implementation-report", Static
            )
            review_report = app.query_one("#detail-review-report", Static)

            assert isinstance(detail_column, VerticalScroll)
            assert "Implemented issue: Example" in render_text(implementation_report)
            assert "Reviewed issue: Example" in render_text(review_report)

            app.action_toggle_detail_view()
            await pilot.pause()

            current_response = app.query_one("#detail-current-response", Static)
            progress_log = app.query_one("#detail-progress-log", Static)
            assert "No assistant response yet." in render_text(current_response)
            assert "No activity yet." in render_text(progress_log)

            app.action_toggle_detail_view()
            await pilot.pause()

            await pilot.press("down")

            failure = app.query_one("#detail-failure", Static)
            assert "Category: agent_error" in render_text(failure)
            assert "Message: backend exited non-zero" in render_text(failure)
            assert "/tmp/artifacts/review.txt" in render_text(failure)

    asyncio.run(run())


def test_current_running_task_defaults_to_live_progress_and_can_switch_views() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            43,
            "Show current task progress log",
            source_order=0,
            status="in_progress",
            acceptance_completed=3,
            acceptance_total=11,
            current_stage_name="implementation",
            implementation_report_text="Implemented issue: Example",
            current_llm_response_text="Working through task",
        )
        task.progress_log.extend(
            [
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:00Z",
                    event_type="backend_started",
                    message="Backend started: http://127.0.0.1:1234",
                    stage_name="implementation",
                ),
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:01Z",
                    event_type="backend_thought",
                    message="Need to inspect [bold]diff[/bold]",
                    stage_name="implementation",
                ),
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:02Z",
                    event_type="backend_tool_use",
                    message="Tool: Bash (bash) [completed]",
                    stage_name="implementation",
                ),
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:03Z",
                    event_type="backend_step_started",
                    message="Step started",
                    stage_name="implementation",
                ),
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:04Z",
                    event_type="backend_step_finished",
                    message="Step finished: plan",
                    stage_name="implementation",
                ),
                TuiLogEntry(
                    timestamp="2026-07-26T12:00:05Z",
                    event_type="backend_debug",
                    message="raw event payload",
                    stage_name="implementation",
                ),
            ]
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(80, 12)) as pilot:
            current_response = app.query_one("#detail-current-response", Static)
            progress_log = app.query_one("#detail-progress-log", Static)
            rendered_progress_log = progress_log.render()
            progress_output = render_text(progress_log)
            expected_lines = [
                "2026-07-26 12:00:00 backend: Backend started: http://127.0.0.1:1234",
                "2026-07-26 12:00:01 thought: Need to inspect [bold]diff[/bold]",
                "2026-07-26 12:00:02 tool: Tool: Bash (bash) [completed]",
                "2026-07-26 12:00:05 debug: raw event payload",
            ]

            assert "Working through task" == render_text(current_response)
            assert progress_output == "\n\n".join(expected_lines)
            assert "implementation |" not in progress_output
            assert "Step started" not in progress_output
            assert "Step finished: plan" not in progress_output
            assert isinstance(rendered_progress_log, Content)
            assert rendered_progress_log.plain == progress_output
            expected_spans: list[tuple[int, int, str | None]] = []
            offset = 0
            for index, line in enumerate(expected_lines):
                expected_spans.append((offset, offset + 20, "dim"))
                offset += len(line)
                if index < len(expected_lines) - 1:
                    offset += 2
            actual_spans = [
                (
                    span.start,
                    span.end,
                    span.style
                    if isinstance(span.style, str)
                    else ("dim" if span.style.dim else None),
                )
                for span in rendered_progress_log.spans
            ]
            assert actual_spans == expected_spans

            app.action_toggle_detail_view()
            await pilot.pause()

            detail_summary = app.query_one("#detail-summary", Static)
            implementation_report = app.query_one(
                "#detail-implementation-report", Static
            )
            assert "View: details" in render_text(detail_summary)
            assert "Implemented issue: Example" in render_text(implementation_report)

    asyncio.run(run())


def test_tab_key_toggles_detail_view_in_live_session() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            43,
            "Show current task progress log",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            implementation_report_text="Implemented issue: Example",
            current_llm_response_text="Current response",
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(80, 12)) as pilot:
            detail_summary = app.query_one("#detail-summary", Static)
            assert "View: live progress" in render_text(detail_summary)

            await pilot.press("tab")
            await pilot.pause()

            detail_summary = app.query_one("#detail-summary", Static)
            implementation_report = app.query_one(
                "#detail-implementation-report", Static
            )
            assert "View: details" in render_text(detail_summary)
            assert "Implemented issue: Example" in render_text(implementation_report)

    asyncio.run(run())


def test_r_key_toggles_commit_report_and_returns_to_prior_view() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.manifest_path = Path("/tmp/run-manifest.json")
        task = make_task(
            51,
            "Add TUI commit message report view",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text="Current response",
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(80, 12)) as pilot:
            app._commit_report_cache = {
                app._commit_report_cache_key(task, store.state.manifest_path): (
                    "Commit report\n"
                    "Scope: task commit history\n\n"
                    "abc1234 feat: add report view\n"
                    "Body line"
                )
            }

            await pilot.press("r")
            await pilot.pause()

            detail_summary = app.query_one("#detail-summary", Static)
            commit_report = app.query_one("#detail-commit-report", Static)
            commit_entry = app.query_one("#detail-commit-entry-1", Static)
            assert "View: commit report" in render_text(detail_summary)
            assert "Scope: task commit history" in render_text(commit_report)
            assert "feat: add report view" in render_text(commit_entry)

            await pilot.press("r")
            await pilot.pause()

            detail_summary = app.query_one("#detail-summary", Static)
            current_response = app.query_one("#detail-current-response", Static)
            assert "View: live progress" in render_text(detail_summary)
            assert "Current response" in render_text(current_response)

    asyncio.run(run())


def test_commit_report_view_hides_scrollbars_and_keeps_keyboard_scrolling() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.manifest_path = Path("/tmp/run-manifest.json")
        task = make_task(77, "Commit report scroll", source_order=0, status="completed")
        store.state.tasks = [task]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 10)) as pilot:
            app._commit_report_cache = {
                app._commit_report_cache_key(task, store.state.manifest_path): (
                    "Commit report\nScope: task commit history\n\n"
                    + "\n\n".join(
                        f"abc12{index} Subject {index}\nbody line {index}"
                        for index in range(20)
                    )
                )
            }

            await pilot.press("r")
            await pilot.pause()
            await pilot.pause()

            detail_column = app.query_one("#detail-view-panel", VerticalScroll)

            assert detail_column.styles.scrollbar_size_vertical == 0
            assert detail_column.styles.scrollbar_size_horizontal == 0
            assert detail_column.max_scroll_y > 0
            assert app._detail_scroll_target() is detail_column
            assert app._detail_scroll_key() == (task.stable_key, "report")

            await pilot.press("home")
            await pilot.pause()

            assert detail_column.scroll_y == 0

            await pilot.press("pagedown")
            await pilot.pause()

            assert detail_column.scroll_y > 0

            await pilot.press("end")
            await pilot.pause()

            assert detail_column.scroll_y == detail_column.max_scroll_y

            await pilot.press("pageup")
            await pilot.pause()

            assert detail_column.scroll_y < detail_column.max_scroll_y

    asyncio.run(run())


def test_question_mark_opens_keybinding_help_without_mutating_tui_state() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        tasks = [
            make_task(
                61,
                "Show TUI keybinding help",
                source_order=0,
                status="todo",
            ),
            make_task(
                62,
                "Keep nav bindings active for help coverage",
                source_order=1,
                status="in_progress",
                current_stage_name="implementation",
            ),
            make_task(
                60,
                "Add TUI current-task return keybinding",
                source_order=2,
                status="todo",
            ),
        ]
        for index in range(40):
            tasks[1].progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = tasks
        store.state.selected_task_index = 1
        store.state.current_task_index = 2

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            detail_column = app.query_one("#detail-view-panel", VerticalScroll)
            await pilot.pause()

            await pilot.press("end")
            await pilot.pause()
            scroll_y_before_help = detail_column.scroll_y
            view_before_help = app._effective_detail_view(tasks[1])

            await pilot.press("?")
            await pilot.pause()

            assert len(app.screen_stack) == 2
            assert render_text(
                app.screen.query_one("#keybinding-help-title", Static)
            ) == ("Keyboard Help")
            assert store.state.selected_task_index == 1
            assert store.state.current_task_index == 2
            assert app._effective_detail_view(tasks[1]) == view_before_help
            assert detail_column.scroll_y == scroll_y_before_help

            entries = keybinding_help_entries(app)
            assert entries["up"] == "Previous task"
            assert entries["down"] == "Next task"
            assert entries["tab"] == "Toggle progress/detail"
            assert entries["r"] == "Toggle commit report"
            assert entries["c"] == "Current task"
            assert entries["ctrl+q"] == "Quit"
            assert entries["pageup"] == "Main pane up"
            assert entries["pagedown"] == "Main pane down"
            assert entries["home"] == "Main pane top"
            assert entries["end"] == "Main pane bottom"

            await pilot.press("?")
            await pilot.pause()

            assert len(app.screen_stack) == 1
            assert store.state.selected_task_index == 1
            assert store.state.current_task_index == 2
            assert app._effective_detail_view(tasks[1]) == view_before_help
            assert detail_column.scroll_y == scroll_y_before_help

    asyncio.run(run())


def test_keybinding_help_escape_closes_and_duplicate_open_requests_do_not_stack() -> (
    None
):
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                61,
                "Show TUI keybinding help",
                source_order=0,
                status="in_progress",
                current_stage_name="implementation",
            )
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 20)) as pilot:
            await pilot.press("?")
            await pilot.pause()

            dialog = app.screen.query_one("#keybinding-help-dialog")
            assert len(app.screen_stack) == 2
            assert dialog.region.width < app.size.width
            assert keybinding_help_entries(app)["?"] == "Help"

            app.action_show_keybinding_help()
            await pilot.pause()

            assert len(app.screen_stack) == 1

            await pilot.press("?")
            await pilot.pause()

            assert len(app.screen_stack) == 2

            await pilot.press("escape")
            await pilot.pause()

            assert len(app.screen_stack) == 1

    asyncio.run(run())


def test_keybinding_help_entries_hide_bindings_with_none_action_state() -> None:
    class CurrentTaskHiddenApp(JeevesHarnessApp):
        def _check_action_state(
            self, action: str, default_namespace: DOMNode
        ) -> bool | None:
            if action == "select_current_task":
                return None
            return super()._check_action_state(action, default_namespace)

    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(61, "Show TUI keybinding help", source_order=0, status="todo"),
            make_task(60, "Add TUI current-task return keybinding", source_order=1),
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 1

        app = CurrentTaskHiddenApp(store)

        async with app.run_test(size=(100, 12)):
            entries = dict(app._keybinding_help_entries())
            assert entries["down"] == "Next task"
            assert "c" not in entries

    asyncio.run(run())


def test_keybinding_help_entries_keep_app_binding_when_focused_widget_shadows_key() -> (
    None
):
    class ShadowBindingWidget(Static):
        can_focus = True
        BINDINGS = [Binding("?", "shadow_help", "Shadowed help")]

        def action_shadow_help(self) -> None:
            return None

    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(61, "Show TUI keybinding help", source_order=0, status="todo")
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 12)) as pilot:
            shadow_widget = ShadowBindingWidget("Shadow")
            await app.query_one("#detail-body").mount(shadow_widget)
            shadow_widget.focus()
            await pilot.pause()

            entries = dict(app._keybinding_help_entries())
            assert entries["?"] == "Help"

    asyncio.run(run())


def test_report_view_scroll_position_persists_for_long_report() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.manifest_path = Path("/tmp/run-manifest.json")
        task = make_task(51, "Report task", source_order=0, status="completed")
        store.state.tasks = [task]
        store.state.selected_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 10)) as pilot:
            app._commit_report_cache = {
                app._commit_report_cache_key(task, store.state.manifest_path): (
                    "Commit report\nScope: task commit history\n\n"
                    + "\n\n".join(
                        f"abc12{index} Subject {index}\nbody line {index}"
                        for index in range(20)
                    )
                )
            }

            await pilot.press("r")
            await pilot.pause()
            await pilot.pause()

            detail_column = app.query_one("#detail-view-panel", VerticalScroll)
            commit_entry = app.query_one("#detail-commit-entry-20", Static)
            commit_entries = [
                widget
                for widget in app.query(Static)
                if widget.id is not None
                and widget.id.startswith("detail-commit-entry-")
            ]

            assert isinstance(detail_column, VerticalScroll)
            assert "Subject 19" in render_text(commit_entry)
            assert len(commit_entries) == 20
            assert app._detail_scroll_key() == (task.stable_key, "report")

    asyncio.run(run())


def test_commit_report_cache_key_refreshes_when_execution_head_changes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    issue_file = repo / "docs/issues/051.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text("# Issue 51\n", encoding="utf-8")
    _write_commit(repo, "README.md", "base\n", "chore: base")

    manifest_path = tmp_path / "run-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "execution_cwd": str(repo),
                "selected_issues": [
                    {
                        "execution_issue_file": str(issue_file),
                        "issue_file": str(issue_file),
                        "issue_title": "Issue 51",
                        "iteration_number": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = TuiSessionStateStore()
    store.state.manifest_path = manifest_path
    task = make_task(51, "Report task", source_order=0, iteration_number=1)
    task.issue_file = issue_file
    app = build_harness_app(store)

    first_key = app._commit_report_cache_key(task, manifest_path)
    _write_commit(repo, "feature.txt", "one\n", "feat: new live commit")
    second_key = app._commit_report_cache_key(task, manifest_path)

    assert first_key != second_key
    assert first_key[:-1] == second_key[:-1]


def test_progress_view_shows_empty_response_and_activity_placeholders() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            47,
            "Split TUI progress response, thoughts, and activity",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(80, 12)) as pilot:
            await pilot.pause()
            issue_panel = app.query_one("#detail-progress-issue-panel", Vertical)
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            activity_panel = app.query_one("#detail-progress-activity-panel", Vertical)
            activity_scroll = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )
            current_response = app.query_one("#detail-current-response", Static)
            progress_log = app.query_one("#detail-progress-log", Static)

            assert issue_panel.has_class("panel")
            assert response_panel.has_class("panel")
            assert activity_panel.has_class("panel")
            assert render_text(current_response) == "No assistant response yet."
            assert render_text(progress_log) == "No activity yet."
            assert activity_scroll.styles.scrollbar_size_vertical == 0
            assert activity_scroll.styles.scrollbar_size_horizontal == 0

    asyncio.run(run())


def test_live_progress_auto_scroll_stops_when_user_scrolls_away() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            43,
            "Show current task progress log",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        for index in range(20):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 10)) as pilot:
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.scroll_y == detail_column.max_scroll_y

            detail_column.scroll_to(y=0, animate=False)
            await pilot.pause()

            task.progress_log.append(
                TuiLogEntry(
                    timestamp="2026-07-26T12:01:00Z",
                    event_type="backend_text",
                    message="line 20",
                    stage_name="implementation",
                )
            )
            store.notify_changed()
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.scroll_y == 0

            detail_column.scroll_end(animate=False, immediate=True, y_axis=True)
            await pilot.pause()

            task.progress_log.append(
                TuiLogEntry(
                    timestamp="2026-07-26T12:01:01Z",
                    event_type="backend_text",
                    message="line 21",
                    stage_name="implementation",
                )
            )
            store.notify_changed()
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.scroll_y == detail_column.max_scroll_y

    asyncio.run(run())


def test_live_progress_auto_scroll_follows_after_refresh_when_at_bottom() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            49,
            "Fix TUI main area scrolling",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        for index in range(20):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 18)) as pilot:
            await pilot.pause()
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.scroll_y == detail_column.max_scroll_y

            task.progress_log.append(
                TuiLogEntry(
                    timestamp="2026-07-26T12:01:00Z",
                    event_type="backend_text",
                    message="line 20",
                    stage_name="implementation",
                )
            )
            store.notify_changed()
            await pilot.pause()
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.scroll_y == detail_column.max_scroll_y

    asyncio.run(run())


def test_page_keys_scroll_main_detail_pane() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            49,
            "Fix TUI main area scrolling",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
        )
        for index in range(30):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 18)) as pilot:
            await pilot.pause()
            detail_column = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            await pilot.press("home")
            await pilot.pause()

            assert detail_column.scroll_y == 0

            await pilot.press("pagedown")
            await pilot.pause()

            assert detail_column.scroll_y > 0

            await pilot.press("end")
            await pilot.pause()

            assert detail_column.scroll_y == detail_column.max_scroll_y

            await pilot.press("pageup")
            await pilot.pause()

            assert detail_column.scroll_y < detail_column.max_scroll_y

            await pilot.press("home")
            await pilot.pause()

            assert detail_column.scroll_y == 0

    asyncio.run(run())


def test_live_progress_only_activity_panel_has_scroll_range() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            67,
            "Split TUI live progress into panels",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text="Current response",
            agent_todos=(
                AgentTodoItem(
                    content="Capture todo snapshot",
                    status="in_progress",
                    priority="high",
                ),
            ),
        )
        for index in range(30):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(90, 14)) as pilot:
            await pilot.pause()
            detail_column = app.query_one("#detail-column", Vertical)
            issue_panel = app.query_one("#detail-progress-issue-panel", Vertical)
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            todo_panel = app.query_one("#detail-progress-todo-panel", Vertical)
            activity_panel = app.query_one("#detail-progress-activity-panel", Vertical)
            activity_scroll = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert detail_column.region.height > 0
            assert issue_panel.region.height > 0
            assert response_panel.region.height > 0
            assert todo_panel.region.height > 0
            assert activity_panel.region.height > 0
            assert activity_scroll.max_scroll_y > 0

    asyncio.run(run())


def test_live_progress_renders_agent_todo_panel_between_response_and_activity() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            101,
            "Show agent todo list in TUI live progress",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text="Current response",
            agent_todos=(
                AgentTodoItem(
                    content="Capture todo snapshot",
                    status="in_progress",
                    priority="high",
                ),
                AgentTodoItem(
                    content="Render panel",
                    status="pending",
                    priority="medium",
                ),
            ),
        )
        task.progress_log.append(
            TuiLogEntry(
                timestamp="2026-07-26T12:00:00Z",
                event_type="backend_tool_use",
                message="Tool: todowrite (todowrite) [completed]",
                stage_name="implementation",
            )
        )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 20)):
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            todo_panel = app.query_one("#detail-progress-todo-panel", Vertical)
            activity_panel = app.query_one("#detail-progress-activity-panel", Vertical)
            todo_body = app.query_one("#detail-progress-todo", Static)

            assert response_panel.region.y < todo_panel.region.y
            assert todo_panel.region.y < activity_panel.region.y
            assert render_text(todo_body) == (
                "[in_progress | high] Capture todo snapshot\n"
                "[pending | medium] Render panel"
            )

    asyncio.run(run())


def test_live_progress_renders_agent_todo_empty_state() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.tasks = [
            make_task(
                101,
                "Show agent todo list in TUI live progress",
                source_order=0,
                status="in_progress",
                current_stage_name="implementation",
                current_llm_response_text="Current response",
            )
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(100, 20)):
            todo_body = app.query_one("#detail-progress-todo", Static)

            assert render_text(todo_body) == "No todo snapshot yet."

    asyncio.run(run())


def test_compact_layout_keeps_live_progress_panels_usable() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            67,
            "Split TUI live progress into panels",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text="Current response",
        )
        for index in range(12):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(70, 18)) as pilot:
            await pilot.pause()
            columns = app.query_one("#harness-columns", Horizontal)
            issue_panel = app.query_one("#detail-progress-issue-panel", Vertical)
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            activity_panel = app.query_one("#detail-progress-activity-panel", Vertical)

            assert columns.has_class("compact")
            assert issue_panel.region.height > 0
            assert response_panel.region.height > 0
            assert activity_panel.region.height > 0

    asyncio.run(run())


def test_live_progress_issue_and_response_panels_grow_to_show_content() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            67,
            "Split TUI live progress into panels with enough room for metadata",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text=(
                "Line one of the assistant response.\n"
                "Line two stays visible.\n"
                "Line three stays visible."
            ),
        )
        task.issue_file = (
            Path("docs/issues/")
            / "067-split-tui-live-progress-into-panels-with-extra-summary.md"
        )
        task.acceptance_completed = 12
        task.acceptance_total = 14
        for index in range(20):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(90, 18)) as pilot:
            await pilot.pause()
            issue_panel = app.query_one("#detail-progress-issue-panel", Vertical)
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            activity_scroll = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )
            detail_summary = app.query_one("#detail-summary", Static)
            current_response = app.query_one("#detail-current-response", Static)

            assert "Acceptance: 12/14" in render_text(detail_summary)
            assert "Current stage: implementation" in render_text(detail_summary)
            assert render_text(current_response).splitlines() == [
                "Line one of the assistant response.",
                "Line two stays visible.",
                "Line three stays visible.",
            ]
            assert issue_panel.region.height > 5
            assert response_panel.region.height > 3
            assert activity_scroll.region.height > 0
            assert activity_scroll.max_scroll_y > 0

    asyncio.run(run())


def test_live_progress_keeps_activity_panel_usable_in_normal_height_terminal() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        task = make_task(
            67,
            "Split TUI live progress into panels with usable activity space",
            source_order=0,
            status="in_progress",
            current_stage_name="implementation",
            current_llm_response_text=(
                "Line one of assistant response.\n"
                "Line two stays visible.\n"
                "Line three stays visible."
            ),
        )
        task.issue_file = (
            Path("docs/issues/")
            / "067-split-tui-live-progress-into-panels-with-usable-activity.md"
        )
        task.acceptance_completed = 12
        task.acceptance_total = 14
        for index in range(20):
            task.progress_log.append(
                TuiLogEntry(
                    timestamp=f"2026-07-26T12:00:{index:02d}Z",
                    event_type="backend_text",
                    message=f"line {index}",
                    stage_name="implementation",
                )
            )
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0

        app = build_harness_app(store)

        async with app.run_test(size=(90, 12)) as pilot:
            await pilot.pause()
            issue_panel = app.query_one("#detail-progress-issue-panel", Vertical)
            response_panel = app.query_one("#detail-progress-response-panel", Vertical)
            activity_panel = app.query_one("#detail-progress-activity-panel", Vertical)
            activity_scroll = app.query_one(
                "#detail-progress-activity-scroll", VerticalScroll
            )

            assert issue_panel.region.height > 5
            assert response_panel.region.height > 3
            assert activity_panel.region.height >= 6
            assert activity_scroll.region.height >= 4
            assert activity_scroll.max_scroll_y > 0

    asyncio.run(run())


def test_terminal_states_remain_visible_until_ctrl_q() -> None:
    async def run_case(task_status: str) -> None:
        store = TuiSessionStateStore()
        task = make_task(
            50,
            "Keep TUI open until explicit Ctrl+Q",
            source_order=0,
            status="in_progress",
            acceptance_completed=7,
            acceptance_total=9,
            current_stage_name="implementation",
        )
        store.state.status = "running"
        store.state.tasks = [task]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0
        quit_requests: list[str] = []

        app = build_harness_app(
            store,
            on_quit_requested=lambda: quit_requests.append(task_status),
        )

        async with app.run_test(size=(100, 20)) as pilot:
            task.status = task_status
            task.current_stage_name = None
            task.finished_at = "2026-07-26T12:05:00+00:00"
            store.state.status = task_status
            store.state.current_task_index = None
            if task_status != "completed":
                task.failure_category = "interrupted"
                task.failure_message = "run stopped"
            store.notify_changed()
            await pilot.pause()

            detail_summary = app.query_one("#detail-summary", Static)
            assert f"Status: {task_status.upper()}" in render_text(detail_summary)

            await pilot.press("q")
            await pilot.pause()

            assert quit_requests == []
            assert render_text(app.query_one("#detail-task-title", Static)) == (
                "Keep TUI open until explicit Ctrl+Q"
            )

            await pilot.press("ctrl+q")

        assert quit_requests == [task_status]

    async def run() -> None:
        for task_status in ("completed", "failed", "interrupted"):
            await run_case(task_status)

    asyncio.run(run())


def test_ctrl_q_requests_quit_during_active_run() -> None:
    async def run() -> None:
        store = TuiSessionStateStore()
        store.state.status = "running"
        store.state.tasks = [
            make_task(
                50,
                "Keep TUI open until explicit Ctrl+Q",
                source_order=0,
                status="in_progress",
                current_stage_name="implementation",
            )
        ]
        store.state.selected_task_index = 0
        store.state.current_task_index = 0
        quit_requests: list[str] = []

        app = build_harness_app(
            store,
            on_quit_requested=lambda: quit_requests.append("quit"),
        )

        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.press("ctrl+q")

        assert quit_requests == ["quit"]

    asyncio.run(run())


def test_plain_terminal_module_remains_usable_without_constructing_tui() -> None:
    renderer = LiveMessageRenderer()

    assert isinstance(renderer, LiveMessageRenderer)

    renderer.reset()
