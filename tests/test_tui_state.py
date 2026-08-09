from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from jeeves_core.core.observer import (
    AgentTodoItem,
    HarnessEvent,
    PlannedTaskObserverEntry,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.issues.tracker import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
)
from jeeves_core.ui.state import TuiSessionStateStore, TuiTaskState

HYDRATE_ISSUE_TITLE = "Hydrate missing TUI acceptance criteria from issue files"
HYDRATE_ISSUE_HEADING = (
    "# Issue 56: Hydrate missing TUI acceptance criteria from issue files"
)
REFRESH_ISSUE_TITLE = "Refresh TUI acceptance criteria with stable issue identity"
REFRESH_ISSUE_HEADING = (
    "# Issue 57: Refresh TUI acceptance criteria with stable issue identity"
)


def make_event(event_type: str, **overrides: object) -> HarnessEvent:
    values: dict[str, Any] = {
        "event_type": event_type,
        "timestamp": "2026-07-26T12:00:00+00:00",
        "run_id": "run-123",
    }
    values.update(overrides)
    return cast(Any, HarnessEvent)(**values)


def make_acceptance_record(
    *,
    record_id: str,
    text: str,
    checked: bool,
    kind: str,
    origin: str,
    state: str = "active",
) -> AcceptanceCriterionRecord:
    return AcceptanceCriterionRecord(
        id=record_id,
        text=text,
        checked=checked,
        kind=cast(Any, kind),
        origin=cast(Any, origin),
        state=cast(Any, state),
    )


def test_planned_tasks_initialize_as_todo_in_source_order() -> None:
    store = TuiSessionStateStore()

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/040.md"),
                    issue_title="Later issue",
                    status="Open",
                    source_order=2,
                    acceptance_completed=1,
                    acceptance_total=3,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(text="Done task", checked=True),
                        AcceptanceCriterionItem(text="Remaining task", checked=False),
                        AcceptanceCriterionItem(
                            text="[Review note] Follow-up note", checked=False
                        ),
                    ),
                ),
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/039.md"),
                    issue_title="Earlier issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=2,
                ),
            ),
        )
    )

    assert [task.issue_title for task in store.state.tasks] == [
        "Earlier issue",
        "Later issue",
    ]
    assert [task.status for task in store.state.tasks] == ["todo", "todo"]
    assert [task.source_order for task in store.state.tasks] == [1, 2]
    assert store.state.tasks[0].acceptance_total == 2
    assert store.state.tasks[1].acceptance_completed == 1
    assert store.state.tasks[1].acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Done task", checked=True),
        AcceptanceCriterionItem(text="Remaining task", checked=False),
        AcceptanceCriterionItem(text="[Review note] Follow-up note", checked=False),
    )


def test_planned_tasks_preserve_persisted_acceptance_records_and_cycle_metadata() -> (
    None
):
    store = TuiSessionStateStore()
    acceptance_records = (
        make_acceptance_record(
            record_id="ac-0001",
            text="Persisted implementation item",
            checked=True,
            kind="implementation",
            origin="model_update",
        ),
        make_acceptance_record(
            record_id="ac-0002",
            text="Persisted review note",
            checked=False,
            kind="review_note",
            origin="model_update",
        ),
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/110.md"),
                    issue_title="Later issue",
                    issue_heading="# Issue 110: Later issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=1,
                    acceptance_total=2,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Persisted implementation item", checked=True
                        ),
                        AcceptanceCriterionItem(
                            text="Persisted review note", checked=False
                        ),
                    ),
                    acceptance_records=acceptance_records,
                    has_persisted_acceptance_state=True,
                    current_issue_cycle=2,
                    max_issue_cycles=3,
                    remaining_issue_cycles=1,
                    post_review_action="advance_cycle",
                    post_review_target_cycle=2,
                ),
            ),
        )
    )

    task = store.state.tasks[0]
    assert task.acceptance_records == acceptance_records
    assert task.has_persisted_acceptance_state is True
    assert task.current_issue_cycle == 2
    assert task.max_issue_cycles == 3
    assert task.remaining_issue_cycles == 1
    assert task.post_review_action == "advance_cycle"
    assert task.post_review_target_cycle == 2


def test_session_waiting_sets_waiting_status_until_new_work_arrives() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/073.md")

    store.on_event(make_event("session_started", status="running"))
    store.on_event(
        make_event(
            "session_waiting",
            status="waiting",
            failure_category="network_unavailable",
            message="jeeves: waiting for actionable issues in GitHub repo acme/widgets",
        )
    )

    assert store.state.status == "waiting"
    assert store.state.status_category == "network_unavailable"
    assert store.state.status_message == (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
    )
    assert store.state.current_stage_name is None

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            status="available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Wait for new issues after empty source",
                    issue_heading="# Issue 73: Wait for new issues after empty source",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert store.state.status == "available"
    assert store.state.status_category is None
    assert store.state.status_message is None

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Wait for new issues after empty source",
            issue_heading="# Issue 73: Wait for new issues after empty source",
            status="selected",
        )
    )

    assert store.state.tasks[0].status == "in_progress"
    assert store.state.current_task_index == 0
    assert store.state.status == "running"


def test_planned_task_snapshot_does_not_clear_waiting_while_task_running() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/073.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Wait for new issues after empty source",
            issue_heading="# Issue 73: Wait for new issues after empty source",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "session_waiting",
            status="waiting",
            failure_category="network_unavailable",
            message="jeeves: waiting for actionable issues in GitHub repo acme/widgets",
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            status="available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Wait for new issues after empty source",
                    issue_heading="# Issue 73: Wait for new issues after empty source",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert store.state.current_task_index == 0
    assert store.state.status == "waiting"
    assert store.state.status_category == "network_unavailable"
    assert store.state.status_message == (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
    )


def test_planned_task_snapshot_preserves_active_planning_task() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/132.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Add planning MCP and task materialization",
            issue_heading="# Issue 132: Add planning MCP and task materialization",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add planning MCP and task materialization",
            issue_heading="# Issue 132: Add planning MCP and task materialization",
            stage_name="planning",
            status="planning_running",
        )
    )

    store.on_event(make_event("planned_task_snapshot_available", planned_tasks=()))

    assert len(store.state.tasks) == 1
    assert store.state.tasks[0].status == "in_progress"
    assert store.state.tasks[0].machine_state == "planning_running"
    assert store.state.current_task_index == 0


def test_startup_empty_planned_snapshot_keeps_provider_poll_failure_visible() -> None:
    store = TuiSessionStateStore()

    store.on_event(make_event("session_started", status="running"))
    store.on_event(
        make_event(
            "session_waiting",
            status="waiting",
            failure_category="network_unavailable",
            message=(
                "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
            ),
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            status="available",
            artifact_paths=(Path("/tmp/run/manifest.json"),),
            planned_tasks=(),
        )
    )

    assert store.state.status == "waiting"
    assert store.state.status_category == "network_unavailable"
    assert store.state.status_message == (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
    )


def test_planned_snapshot_does_not_clear_risky_no_planning_warning() -> None:
    store = TuiSessionStateStore()

    store.on_event(
        make_event(
            "session_waiting",
            status="waiting",
            failure_category="risky_no_planning",
            message="remove --no-planning or pass --allow-large-no-planning",
        )
    )
    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            status="available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/152.md"),
                    issue_title="Warn before large no-planning runs",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=8,
                ),
            ),
        )
    )

    assert store.state.status == "waiting"
    assert store.state.status_category == "risky_no_planning"
    assert store.state.status_message == (
        "remove --no-planning or pass --allow-large-no-planning"
    )


def test_remote_poll_recovery_empty_snapshot_clears_provider_poll_failure() -> None:
    store = TuiSessionStateStore()

    store.on_event(make_event("session_started", status="running"))
    store.on_event(
        make_event(
            "session_waiting",
            status="waiting",
            failure_category="network_unavailable",
            message=(
                "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
            ),
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            status="available",
            planned_tasks=(),
        )
    )

    assert store.state.status == "available"
    assert store.state.status_category is None
    assert store.state.status_message is None


def test_selection_auto_follows_current_until_user_selects_another_task() -> None:
    store = TuiSessionStateStore()
    first_issue = Path("/tmp/issues/040.md")
    second_issue = Path("/tmp/issues/041.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=first_issue,
                    issue_title="First issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=second_issue,
                    issue_title="Second issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert store.state.selected_task_index == 0

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=first_issue,
            issue_title="First issue",
            status="selected",
        )
    )

    assert store.state.current_task_index == 0
    assert store.state.selected_task_index == 0

    assert store.select_task_by_index(1) is True
    assert store.state.selected_task_index == 1

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=first_issue,
            issue_title="First issue",
            status="selected",
        )
    )

    assert store.state.current_task_index == 0
    assert store.state.selected_task_index == 1


def test_selection_noop_keeps_auto_follow_enabled() -> None:
    store = TuiSessionStateStore()
    first_issue = Path("/tmp/issues/040.md")
    second_issue = Path("/tmp/issues/041.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=first_issue,
                    issue_title="First issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=second_issue,
                    issue_title="Second issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=first_issue,
            issue_title="First issue",
            status="selected",
        )
    )

    assert store.select_task_by_index(0) is False

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=second_issue,
            issue_title="Second issue",
            status="selected",
        )
    )

    assert store.state.current_task_index == 1
    assert store.state.selected_task_index == 1


def test_select_current_task_reselects_current_and_restores_auto_follow() -> None:
    store = TuiSessionStateStore()
    first_issue = Path("/tmp/issues/040.md")
    second_issue = Path("/tmp/issues/041.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=first_issue,
                    issue_title="First issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=second_issue,
                    issue_title="Second issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=first_issue,
            issue_title="First issue",
            status="selected",
        )
    )

    changed_notifications: list[None] = []
    store.add_listener(lambda: changed_notifications.append(None))

    assert store.select_task_by_index(1) is True
    assert store.state.selected_task_index == 1
    assert store._selection_follows_current is False

    changed_notifications.clear()
    assert store.select_current_task() is True
    assert store.state.selected_task_index == 0
    assert store._selection_follows_current is True
    assert changed_notifications == [None]

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=second_issue,
            issue_title="Second issue",
            status="selected",
        )
    )

    assert store.state.current_task_index == 1
    assert store.state.selected_task_index == 1


def test_select_current_task_is_noop_without_valid_current_task() -> None:
    store = TuiSessionStateStore()
    first_issue = Path("/tmp/issues/040.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=first_issue,
                    issue_title="First issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.state.selected_task_index = 0

    changed_notifications: list[None] = []
    store.add_listener(lambda: changed_notifications.append(None))

    assert store.select_current_task() is False
    assert store.state.selected_task_index == 0

    store.state.current_task_index = 5
    assert store.select_current_task() is False
    assert store.state.selected_task_index == 0
    assert changed_notifications == []


def test_select_current_task_is_noop_when_already_selected_and_following() -> None:
    store = TuiSessionStateStore()
    first_issue = Path("/tmp/issues/040.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=first_issue,
                    issue_title="First issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=first_issue,
            issue_title="First issue",
            status="selected",
        )
    )

    changed_notifications: list[None] = []
    store.add_listener(lambda: changed_notifications.append(None))

    assert store.select_current_task() is False
    assert store.state.selected_task_index == 0
    assert store._selection_follows_current is True
    assert changed_notifications == []


def test_planned_refresh_insertion_before_current_preserves_current_identity() -> None:
    store = TuiSessionStateStore()
    current_issue = Path("/tmp/issues/041.md")
    trailing_issue = Path("/tmp/issues/042.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=current_issue,
                    issue_title="Current issue",
                    issue_heading="# Issue 41: Current issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=trailing_issue,
                    issue_title="Trailing issue",
                    issue_heading="# Issue 42: Trailing issue",
                    status="Open",
                    source_order=2,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=current_issue,
            issue_title="Current issue",
            issue_heading="# Issue 41: Current issue",
            status="selected",
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/040.md"),
                    issue_title="Inserted issue",
                    issue_heading="# Issue 40: Inserted issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=current_issue,
                    issue_title="Current issue",
                    issue_heading="# Issue 41: Current issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=trailing_issue,
                    issue_title="Trailing issue",
                    issue_heading="# Issue 42: Trailing issue",
                    status="Open",
                    source_order=2,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert store.state.current_task_index == 1
    assert store.state.selected_task_index == 1
    assert store.state.tasks[1].issue_file == current_issue
    assert store.state.tasks[1].issue_heading == "# Issue 41: Current issue"


def test_planned_refresh_insertion_before_selected_preserves_manual_selection() -> None:
    store = TuiSessionStateStore()
    current_issue = Path("/tmp/issues/041.md")
    selected_issue = Path("/tmp/issues/042.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=current_issue,
                    issue_title="Current issue",
                    issue_heading="# Issue 41: Current issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=selected_issue,
                    issue_title="Selected issue",
                    issue_heading="# Issue 42: Selected issue",
                    status="Open",
                    source_order=2,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=current_issue,
            issue_title="Current issue",
            issue_heading="# Issue 41: Current issue",
            status="selected",
        )
    )
    assert store.select_task_by_index(1) is True

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/040.md"),
                    issue_title="Inserted issue",
                    issue_heading="# Issue 40: Inserted issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=current_issue,
                    issue_title="Current issue",
                    issue_heading="# Issue 41: Current issue",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=selected_issue,
                    issue_title="Selected issue",
                    issue_heading="# Issue 42: Selected issue",
                    status="Open",
                    source_order=2,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert store.state.current_task_index == 1
    assert store.state.selected_task_index == 2
    assert store.state.tasks[2].issue_file == selected_issue
    assert store.state.tasks[2].issue_heading == "# Issue 42: Selected issue"


def test_worktree_live_events_merge_into_existing_planned_task() -> None:
    store = TuiSessionStateStore()
    original_issue = Path("/tmp/issues/055.md")
    execution_issue = Path("/tmp/worktree/docs/issues/055.md")
    acceptance_items = (
        AcceptanceCriterionItem(text="Keep planned acceptance", checked=False),
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=original_issue,
                    issue_title="Preserve TUI task identity",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=acceptance_items,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=execution_issue,
            original_issue_file=original_issue,
            execution_issue_file=execution_issue,
            issue_title="Preserve TUI task identity",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=execution_issue,
            original_issue_file=original_issue,
            execution_issue_file=execution_issue,
            issue_title="Preserve TUI task identity",
            stage_name="implementation",
            artifact_paths=(Path("/tmp/issue-055.prompt.md"),),
        )
    )

    assert len(store.state.tasks) == 1
    task = store.state.tasks[0]
    assert task.issue_file == original_issue
    assert task.issue_file_aliases == (original_issue, execution_issue)
    assert task.status == "in_progress"
    assert task.current_stage_name == "implementation"
    assert task.acceptance_criteria_items == acceptance_items
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 1


def test_same_file_sections_stay_distinct_when_live_events_arrive() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/048.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="First section",
                    issue_heading="# Issue 48: First section",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Second section",
                    issue_heading="# Issue 49: Second section",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Second section",
            issue_heading="# Issue 49: Second section",
            status="selected",
        )
    )

    assert len(store.state.tasks) == 2
    assert store.state.current_task_index == 1
    assert store.state.tasks[0].status == "todo"
    assert store.state.tasks[1].status == "in_progress"
    assert store.state.tasks[1].issue_heading == "# Issue 49: Second section"


def test_hydrate_from_manifest_restores_resumed_task_without_duplicate_cards() -> None:
    store = TuiSessionStateStore()
    artifact_dir = Path("/tmp/artifacts")
    original_issue = artifact_dir / "source-issues/045.md"
    execution_issue = artifact_dir / "worktree/docs/issues/045.md"

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "started_at": "2026-07-26T12:00:00+00:00",
            "finished_at": None,
            "selected_issues": [
                {
                    "issue_file": "worktree/docs/issues/045.md",
                    "original_issue_file": "source-issues/045.md",
                    "execution_issue_file": "worktree/docs/issues/045.md",
                    "issue_title": "Integrate TUI with harness runtime",
                    "issue_heading": "# Issue 45: Integrate TUI with harness runtime",
                    "iteration_number": 1,
                    "current_state": "implementation_done",
                    "failure_category": None,
                    "failure_message": None,
                    "status_history": [
                        {"recorded_at": "2026-07-26T12:00:01+00:00"},
                        {"recorded_at": "2026-07-26T12:00:10+00:00"},
                    ],
                    "stages": [
                        {
                            "stage_name": "implementation",
                            "status": "completed",
                            "prompt_snapshot_path": "iteration-001-implement.prompt.md",
                            "raw_output_path": "iteration-001-implement.output",
                            "final_report_text": "\n".join(
                                [
                                    (
                                        "Implemented issue: Integrate TUI with "
                                        "harness runtime"
                                    ),
                                    "Branch: issue-45-tui-runtime",
                                    "Changed files: abc123",
                                    "Quality gates: none",
                                    "Assumptions: none",
                                    "Follow-up: none",
                                ]
                            ),
                            "token_usage": {"total_tokens": 7},
                            "elapsed_time_seconds": 2.5,
                            "backend_return_code": 0,
                            "failure_category": None,
                            "failure_message": None,
                        }
                    ],
                }
            ],
        },
        artifact_dir=artifact_dir,
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=original_issue,
                    issue_title="Integrate TUI with harness runtime",
                    status="Open",
                    source_order=1,
                    acceptance_completed=5,
                    acceptance_total=15,
                ),
            ),
        )
    )

    assert store.state.run_id == "run-123"
    assert len(store.state.tasks) == 1
    task = store.state.tasks[0]
    assert task.issue_file == original_issue
    assert set(task.issue_file_aliases) == {execution_issue, original_issue}
    assert task.status == "in_progress"
    assert task.source_order == 1
    assert task.iteration_number == 1
    assert task.issue_heading == "# Issue 45: Integrate TUI with harness runtime"
    assert task.acceptance_completed == 5
    assert task.acceptance_total == 15
    assert task.implementation_report_text is not None
    assert task.current_llm_response_text == task.implementation_report_text
    assert task.usage_totals.total_tokens == 7
    assert task.stages[0].artifact_paths == (
        artifact_dir / "iteration-001-implement.prompt.md",
        artifact_dir / "iteration-001-implement.output",
    )


def test_hydrated_title_task_upgrades_identity_without_duplicates() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/066.md")

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Preserve TUI current task across planned refreshes",
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=Path("/tmp/artifacts"),
    )

    assert len(store.state.tasks) == 1
    assert store.state.current_task_index == 0
    assert store.state.tasks[0].issue_heading is None

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Preserve TUI current task across planned refreshes",
                    issue_heading=(
                        "# Issue 66: Preserve TUI current task across planned refreshes"
                    ),
                    status="Open",
                    source_order=0,
                    acceptance_completed=1,
                    acceptance_total=2,
                ),
            ),
        )
    )

    assert len(store.state.tasks) == 1
    assert store.state.current_task_index == 0
    task = store.state.tasks[0]
    assert task.issue_heading == (
        "# Issue 66: Preserve TUI current task across planned refreshes"
    )
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Preserve TUI current task across planned refreshes",
            issue_heading=(
                "# Issue 66: Preserve TUI current task across planned refreshes"
            ),
            status="implementation_done",
        )
    )

    assert len(store.state.tasks) == 1
    assert store.state.current_task_index == 0
    assert store.state.selected_task_index == 0
    assert store.state.tasks[0].status == "in_progress"


def test_hydrated_recovery_task_keeps_single_card_on_later_snapshot() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/071-alpha.md")

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-071-alpha",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Alpha recover",
                    "issue_heading": "# Issue 71: Alpha recover",
                    "iteration_number": 1,
                    "current_state": "selected",
                    "acceptance_criteria_items": [
                        {"text": "Recover alpha", "checked": False}
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=Path("/tmp/artifacts"),
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Alpha recover",
                    issue_heading="# Issue 71: Alpha recover",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(text="Recover alpha", checked=False),
                    ),
                ),
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/071-beta.md"),
                    issue_title="Beta recover",
                    issue_heading="# Issue 71: Beta recover",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert [task.issue_title for task in store.state.tasks] == [
        "Alpha recover",
        "Beta recover",
    ]
    assert len(store.state.tasks) == 2
    assert store.state.current_task_index == 0
    assert store.state.tasks[0].status == "in_progress"
    assert store.state.tasks[1].status == "todo"


def test_title_only_live_event_stays_ambiguous_for_same_file_duplicate_titles() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/066.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Duplicate title",
                    issue_heading="# Issue 66: Duplicate title",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Duplicate title",
                    issue_heading="# Issue 67: Duplicate title",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Duplicate title",
            status="implementation_running",
        )
    )

    assert len(store.state.tasks) == 3
    assert [task.issue_heading for task in store.state.tasks] == [
        "# Issue 66: Duplicate title",
        "# Issue 67: Duplicate title",
        None,
    ]
    assert [task.status for task in store.state.tasks[:2]] == ["todo", "todo"]
    assert store.state.tasks[2].status == "in_progress"


def test_non_worktree_live_events_do_not_duplicate_planned_task() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/055.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Preserve TUI task identity",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            original_issue_file=issue_file,
            execution_issue_file=issue_file,
            issue_title="Preserve TUI task identity",
            status="selected",
        )
    )

    assert len(store.state.tasks) == 1
    assert store.state.tasks[0].issue_file == issue_file
    assert store.state.tasks[0].issue_file_aliases == (issue_file,)


def test_planned_refresh_merges_active_worktree_task_without_dropping_live_state() -> (
    None
):
    store = TuiSessionStateStore()
    original_issue = Path("/tmp/issues/055.md")
    execution_issue = Path("/tmp/worktree/docs/issues/055.md")
    artifact = Path("/tmp/issue-055.output")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=execution_issue,
            original_issue_file=original_issue,
            execution_issue_file=execution_issue,
            issue_title="Preserve TUI task identity",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=execution_issue,
            original_issue_file=original_issue,
            execution_issue_file=execution_issue,
            issue_title="Preserve TUI task identity",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=execution_issue,
            original_issue_file=original_issue,
            execution_issue_file=execution_issue,
            issue_title="Preserve TUI task identity",
            stage_name="implementation",
            artifact_paths=(artifact,),
        )
    )
    store.on_event(make_event("backend_thought", message="live progress"))
    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=3),
            total_usage=UsageTotals(total_tokens=3),
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=original_issue,
                    issue_title="Preserve TUI task identity",
                    status="Open",
                    source_order=0,
                    acceptance_completed=1,
                    acceptance_total=2,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Merge planned card", checked=True
                        ),
                        AcceptanceCriterionItem(text="Keep live state", checked=False),
                    ),
                ),
            ),
        )
    )

    assert len(store.state.tasks) == 1
    task = store.state.tasks[0]
    assert task.issue_file == original_issue
    assert task.status == "in_progress"
    assert task.current_stage_name == "implementation"
    assert task.stages[0].artifact_paths == (artifact,)
    assert task.stages[0].token_usage is not None
    assert task.stages[0].token_usage.total_tokens == 3
    assert [entry.message for entry in task.progress_log] == ["live progress"]
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2


def test_hydrate_completed_task_from_older_manifest_reloads_acceptance_items(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "045.md"
    issue_file.write_text(
        "# Issue 45: Integrate TUI with harness runtime\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Resume completed acceptance counts\n"
        "  - [ ] Render hydrated checklist\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Integrate TUI with harness runtime",
                    "issue_heading": "# Issue 45: Integrate TUI with harness runtime",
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

    task = store.state.tasks[0]
    assert task.status == "completed"
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Resume completed acceptance counts", checked=True
        ),
        AcceptanceCriterionItem(text="Render hydrated checklist", checked=False),
    )


def test_hydrate_from_manifest_restores_latest_todo_snapshot_from_timeline(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    (artifact_dir / "event-timeline.jsonl").write_text(
        "\n".join(
            [
                '{"event_type":"tool_use","issue_title":"Restore todos",'
                '"iteration_number":1,"payload":{"tool":"todowrite",'
                '"todos":[{"content":"First","status":"pending",'
                '"priority":"low"}]}}',
                '{"event_type":"tool_use","issue_title":"Restore todos",'
                '"iteration_number":1,"payload":{"tool":"todowrite",'
                '"todos":[{"content":"Second","status":"completed",'
                '"priority":"high"}]}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-restore-todos",
            "status": "running",
            "timeline_path": "event-timeline.jsonl",
            "selected_issues": [
                {
                    "issue_file": str(tmp_path / "045.md"),
                    "issue_title": "Restore todos",
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=artifact_dir,
    )

    assert store.state.tasks[0].agent_todos == (
        AgentTodoItem(content="Second", status="completed", priority="high"),
    )


def test_hydrate_in_progress_task_from_older_manifest_reloads_acceptance_items(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "056.md"
    issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Completed task counts load\n"
        "  - [ ] In-progress task counts load\n",
        encoding="utf-8",
    )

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
                    "current_state": "implementation_running",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.status == "in_progress"
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Completed task counts load", checked=True),
        AcceptanceCriterionItem(text="In-progress task counts load", checked=False),
    )
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2


def test_hydrate_worktree_manifest_uses_original_issue_file_when_execution_missing(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    original_issue_file = tmp_path / "source" / "056.md"
    original_issue_file.parent.mkdir(parents=True)
    original_issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Prefer original issue file when worktree file is gone\n"
        "  - [ ] Keep deterministic fallback order\n",
        encoding="utf-8",
    )
    fallback_issue_file = tmp_path / "fallback" / "056.md"
    fallback_issue_file.parent.mkdir(parents=True)
    fallback_issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Wrong fallback file\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": "../fallback/056.md",
                    "original_issue_file": "../source/056.md",
                    "execution_issue_file": "worktree/docs/issues/056.md",
                    "issue_title": HYDRATE_ISSUE_TITLE,
                    "issue_heading": HYDRATE_ISSUE_HEADING,
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=artifact_dir,
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Prefer original issue file when worktree file is gone",
            checked=True,
        ),
        AcceptanceCriterionItem(
            text="Keep deterministic fallback order", checked=False
        ),
    )
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2


def test_hydrate_from_older_manifest_without_issue_file_keeps_defaults() -> None:
    store = TuiSessionStateStore()

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": "/tmp/issues/missing-045.md",
                    "issue_title": "Integrate TUI with harness runtime",
                    "issue_heading": "# Issue 45: Integrate TUI with harness runtime",
                    "iteration_number": 1,
                    "current_state": "selected",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=Path("/tmp/artifacts"),
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == ()
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 0


def test_hydrate_from_manifest_preserves_non_empty_acceptance_items(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "056.md"
    issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] New file content should not replace manifest data\n"
        "  - [ ] Wrong fallback overwrite\n",
        encoding="utf-8",
    )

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
                    "current_state": "implementation_running",
                    "acceptance_criteria_items": [
                        {
                            "text": "Manifest acceptance item stays authoritative",
                            "checked": False,
                        }
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Manifest acceptance item stays authoritative", checked=False
        ),
    )
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 1


def test_hydrate_from_manifest_reads_structured_acceptance_state_without_snapshot(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "056-structured.md"
    issue_file.write_text(
        "# Issue 56: Structured acceptance hydration\n- **Status**: Open\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-structured",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Structured acceptance hydration",
                    "issue_heading": "# Issue 56: Structured acceptance hydration",
                    "issue_provider_type": "github",
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "acceptance_state": [
                        {
                            "id": "ac-0001",
                            "text": "Persist structured state",
                            "checked": True,
                            "kind": "implementation",
                            "origin": "provider_materialized",
                            "state": "active",
                        },
                        {
                            "id": "ac-0002",
                            "text": "Dropped note",
                            "checked": False,
                            "kind": "review_note",
                            "origin": "model_update",
                            "state": "dropped",
                        },
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Persist structured state", checked=True),
    )
    assert task.acceptance_records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Persist structured state",
            checked=True,
            kind="implementation",
            origin="provider_materialized",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Dropped note",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="dropped",
        ),
    )
    assert task.has_persisted_acceptance_state is True
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 1


def test_hydrate_from_manifest_reads_cycle_metadata_for_follow_up_issue(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "110-follow-up.md"
    issue_file.write_text(
        "# Issue 110: Follow-up cycle\n- **Status**: Open\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-follow-up",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Follow-up cycle",
                    "issue_heading": "# Issue 110: Follow-up cycle",
                    "iteration_number": 2,
                    "current_state": "implementation_running",
                    "current_issue_cycle": 2,
                    "max_issue_cycles": 4,
                    "remaining_issue_cycles": 2,
                    "post_review_action": "advance_cycle",
                    "post_review_target_cycle": 2,
                    "acceptance_state": [
                        {
                            "id": "ac-0001",
                            "text": "Persist follow-up item",
                            "checked": False,
                            "kind": "review_note",
                            "origin": "model_update",
                            "state": "active",
                        }
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.current_issue_cycle == 2
    assert task.max_issue_cycles == 4
    assert task.remaining_issue_cycles == 2
    assert task.post_review_action == "advance_cycle"
    assert task.post_review_target_cycle == 2
    assert task.has_persisted_acceptance_state is True


def test_hydrate_from_manifest_keeps_dropped_only_structured_acceptance_state(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "056-dropped.md"
    issue_file.write_text(
        "# Issue 56: Structured acceptance hydration\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Issue file fallback should stay unused\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-dropped-only",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Structured acceptance hydration",
                    "issue_heading": "# Issue 56: Structured acceptance hydration",
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "acceptance_state": [
                        {
                            "id": "ac-0001",
                            "text": "Dropped note",
                            "checked": False,
                            "kind": "review_note",
                            "origin": "model_update",
                            "state": "dropped",
                        }
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == ()
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 0


def test_hydrate_from_manifest_keeps_intentionally_empty_structured_acceptance_state(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "056-empty.md"
    issue_file.write_text(
        "# Issue 56: Structured acceptance hydration\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Issue file fallback should stay unused\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-empty-structured",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Structured acceptance hydration",
                    "issue_heading": "# Issue 56: Structured acceptance hydration",
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "acceptance_state": [],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == ()
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 0


def test_issue_file_refresh_does_not_override_persisted_acceptance_state(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "110-persisted.md"
    issue_file.write_text(
        "# Issue 110: Persisted acceptance wins\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Markdown fallback item\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-persisted-win",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(issue_file),
                    "issue_title": "Persisted acceptance wins",
                    "issue_heading": "# Issue 110: Persisted acceptance wins",
                    "iteration_number": 1,
                    "current_state": "implementation_done",
                    "acceptance_state": [
                        {
                            "id": "ac-0001",
                            "text": "Persisted acceptance item",
                            "checked": False,
                            "kind": "review_note",
                            "origin": "model_update",
                            "state": "active",
                        }
                    ],
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=tmp_path / "artifacts",
    )

    task = store.state.tasks[0]
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Persisted acceptance wins",
            issue_heading="# Issue 110: Persisted acceptance wins",
            status="review_done",
        )
    )

    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Persisted acceptance item", checked=False),
    )
    assert task.acceptance_records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Persisted acceptance item",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="active",
        ),
    )


def test_issue_state_refresh_reads_updated_persisted_acceptance_from_manifest(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "110-persisted.md"
    issue_file.write_text(
        "# Issue 110: Persisted acceptance wins\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Markdown fallback item\n",
        encoding="utf-8",
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest_path = artifact_dir / "run-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "run_id": "run-persisted-win",
                "selected_issues": [
                    {
                        "issue_file": str(issue_file),
                        "issue_title": "Persisted acceptance wins",
                        "issue_heading": "# Issue 110: Persisted acceptance wins",
                        "acceptance_state": [
                            {
                                "id": "ac-0001",
                                "text": "Persisted acceptance item",
                                "checked": True,
                                "kind": "implementation",
                                "origin": "model_update",
                                "state": "active",
                            }
                        ],
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    store.state.manifest_path = manifest_path
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Persisted acceptance wins",
            issue_heading="# Issue 110: Persisted acceptance wins",
            status="selected",
        )
    )
    task = store.state.tasks[0]
    task.has_persisted_acceptance_state = True

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Persisted acceptance wins",
            issue_heading="# Issue 110: Persisted acceptance wins",
            status="review_done",
        )
    )

    assert task.acceptance_completed == 1
    assert task.acceptance_total == 1
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Persisted acceptance item", checked=True),
    )


def test_planned_snapshot_refresh_updates_preserved_completed_task_from_manifest(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    completed_issue = tmp_path / "110-completed.md"
    next_issue = tmp_path / "111-next.md"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest_path = artifact_dir / "run-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "run_id": "run-completed-refresh",
                "selected_issues": [
                    {
                        "issue_file": str(completed_issue),
                        "issue_title": "Completed task",
                        "issue_heading": "# Issue 110: Completed task",
                        "current_state": "review_done",
                        "acceptance_state": [
                            {
                                "id": "ac-0001",
                                "text": "Persisted completion",
                                "checked": True,
                                "kind": "implementation",
                                "origin": "model_update",
                                "state": "active",
                            }
                        ],
                        "status_history": [
                            {"recorded_at": "2026-07-26T12:00:01+00:00"}
                        ],
                        "stages": [],
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    store.state.manifest_path = manifest_path
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=completed_issue,
            issue_title="Completed task",
            issue_heading="# Issue 110: Completed task",
            status="review_done",
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=next_issue,
                    issue_title="Next task",
                    issue_heading="# Issue 111: Next task",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(text="Next item", checked=False),
                    ),
                ),
            ),
        )
    )

    completed_task = next(
        task for task in store.state.tasks if task.issue_title == "Completed task"
    )
    assert completed_task.acceptance_completed == 1
    assert completed_task.acceptance_total == 1
    assert completed_task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Persisted completion", checked=True),
    )


def test_completed_stage_refreshes_acceptance_items_from_issue_file(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "048-issue.md"
    issue_file.write_text(
        "# Issue 48: Render acceptance criteria in TUI details\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Planned snapshot includes acceptance items\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Render acceptance criteria in TUI details",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    issue_heading=(
                        "# Issue 48: Render acceptance criteria in TUI details"
                    ),
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Planned snapshot includes acceptance items",
                            checked=False,
                        ),
                    ),
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Render acceptance criteria in TUI details",
            status="selected",
        )
    )

    issue_file.write_text(
        "# Issue 48: Render acceptance criteria in TUI details\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Planned snapshot includes acceptance items\n"
        "  - [ ] Detail view renders acceptance items\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Render acceptance criteria in TUI details",
            stage_name="implementation",
            status="completed",
        )
    )

    task = store.state.tasks[0]
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Planned snapshot includes acceptance items", checked=True
        ),
        AcceptanceCriterionItem(
            text="Detail view renders acceptance items", checked=False
        ),
    )


def test_hydrated_worktree_stage_refresh_prefers_execution_issue_file(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    original_issue_file = tmp_path / "source" / "056.md"
    original_issue_file.parent.mkdir(parents=True)
    execution_issue_file = artifact_dir / "worktree" / "docs" / "issues" / "056.md"
    execution_issue_file.parent.mkdir(parents=True)
    original_issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Stale source issue criteria\n",
        encoding="utf-8",
    )
    execution_issue_file.write_text(
        "# Issue 56: Hydrate missing TUI acceptance criteria from issue files\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Fresh execution copy criteria\n"
        "  - [ ] Keep stage refresh on execution copy\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-123",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": "worktree/docs/issues/056.md",
                    "original_issue_file": "../source/056.md",
                    "execution_issue_file": "worktree/docs/issues/056.md",
                    "issue_title": HYDRATE_ISSUE_TITLE,
                    "issue_heading": HYDRATE_ISSUE_HEADING,
                    "iteration_number": 1,
                    "current_state": "implementation_running",
                    "status_history": [{"recorded_at": "2026-07-26T12:00:01+00:00"}],
                    "stages": [],
                }
            ],
        },
        artifact_dir=artifact_dir,
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=execution_issue_file,
            original_issue_file=original_issue_file,
            execution_issue_file=execution_issue_file,
            issue_title=HYDRATE_ISSUE_TITLE,
            issue_heading=HYDRATE_ISSUE_HEADING,
            stage_name="implementation",
            status="completed",
        )
    )

    task = store.state.tasks[0]
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Fresh execution copy criteria", checked=True),
        AcceptanceCriterionItem(
            text="Keep stage refresh on execution copy", checked=False
        ),
    )
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2


def test_completed_stage_refresh_uses_exact_issue_heading_for_duplicate_titles(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "048-issue.md"
    issue_file.write_text(
        "# Issue 48: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First section task\n\n"
        "# Issue 49: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Second section task\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Duplicate title",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    issue_heading="# Issue 49: Duplicate title",
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Second section task",
                            checked=False,
                        ),
                    ),
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Duplicate title",
            issue_heading="# Issue 49: Duplicate title",
            status="selected",
        )
    )

    issue_file.write_text(
        "# Issue 48: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] First section task\n\n"
        "# Issue 49: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Second section task\n"
        "  - [ ] Second section follow-up\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Duplicate title",
            issue_heading="# Issue 49: Duplicate title",
            stage_name="implementation",
            status="completed",
        )
    )

    task = store.state.tasks[0]
    assert task.issue_heading == "# Issue 49: Duplicate title"
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Second section task", checked=True),
        AcceptanceCriterionItem(text="Second section follow-up", checked=False),
    )


def test_completed_stage_refresh_skips_ambiguous_duplicate_title_fallback(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "048-issue.md"
    issue_file.write_text(
        "# Issue 48: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] First section task\n\n"
        "# Issue 49: Duplicate title\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Second section task\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Duplicate title",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Keep existing acceptance", checked=False
                        ),
                    ),
                ),
            ),
        )
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Duplicate title",
            stage_name="implementation",
            status="completed",
        )
    )

    task = store.state.tasks[0]
    assert task.issue_heading is None
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 1
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Keep existing acceptance", checked=False),
    )


def test_completed_review_stage_refreshes_acceptance_criteria(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "057-issue.md"
    issue_file.write_text(
        "# Issue 57: Refresh TUI acceptance criteria with stable issue identity\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Review result written\n"
        "  - [ ] Follow-up review note remains open\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title=REFRESH_ISSUE_TITLE,
                    issue_heading=REFRESH_ISSUE_HEADING,
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(text="Old review state", checked=False),
                    ),
                ),
            ),
        )
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title=REFRESH_ISSUE_TITLE,
            issue_heading=REFRESH_ISSUE_HEADING,
            stage_name="review",
            status="completed",
        )
    )

    task = store.state.tasks[0]
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Review result written", checked=True),
        AcceptanceCriterionItem(
            text="Follow-up review note remains open", checked=False
        ),
    )


def test_terminal_issue_state_refreshes_acceptance_criteria_once_more(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "057-issue.md"
    issue_heading = REFRESH_ISSUE_HEADING
    issue_title = REFRESH_ISSUE_TITLE
    issue_file.write_text(
        f"{issue_heading}\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Before terminal refresh\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title=issue_title,
            issue_heading=issue_heading,
            status="selected",
        )
    )

    issue_file.write_text(
        f"{issue_heading}\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] After terminal refresh\n"
        "  - [ ] Keep counts synced\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title=issue_title,
            issue_heading=issue_heading,
            stage_name="review",
            status="review_done",
        )
    )

    task = store.state.tasks[0]
    assert task.status == "completed"
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="After terminal refresh", checked=True),
        AcceptanceCriterionItem(text="Keep counts synced", checked=False),
    )


def test_failed_refresh_preserves_existing_non_empty_acceptance(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    issue_file = tmp_path / "057-issue.md"
    issue_heading = REFRESH_ISSUE_HEADING
    issue_title = REFRESH_ISSUE_TITLE
    issue_file.write_text(
        f"{issue_heading}\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Existing acceptance survives refresh failure\n",
        encoding="utf-8",
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                    acceptance_criteria_items=(
                        AcceptanceCriterionItem(
                            text="Existing acceptance survives refresh failure",
                            checked=False,
                        ),
                    ),
                ),
            ),
        )
    )
    issue_file.unlink()

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title=issue_title,
            issue_heading=issue_heading,
            stage_name="review",
            status="failed",
        )
    )

    task = store.state.tasks[0]
    assert task.status == "failed"
    assert task.acceptance_completed == 0
    assert task.acceptance_total == 1
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Existing acceptance survives refresh failure",
            checked=False,
        ),
    )


def test_store_reduces_completed_task_reports_usage_and_bounded_logs() -> None:
    store = TuiSessionStateStore(max_live_messages=2)
    issue_file = Path("/tmp/issues/040.md")
    implementation_prompt = Path("/tmp/implementation-prompt.md")
    implementation_output = Path("/tmp/implementation-output.txt")
    review_prompt = Path("/tmp/review-prompt.md")
    review_output = Path("/tmp/review-output.txt")

    store.on_event(make_event("session_started", status="running"))
    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Add TUI session state store",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=12,
                ),
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/issues/041.md"),
                    issue_title="Future task",
                    status="Open",
                    source_order=1,
                    acceptance_completed=0,
                    acceptance_total=3,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            iteration_number=1,
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="selection",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="started",
            artifact_paths=(implementation_prompt, implementation_output),
        )
    )
    store.on_event(
        make_event(
            "backend_started",
            backend_url="http://127.0.0.1:1234",
            output_path=implementation_output,
        )
    )
    store.on_event(make_event("backend_text", message="first live line"))
    store.on_event(make_event("backend_step_finished", step_reason="plan"))
    store.on_event(make_event("backend_thought", message="thinking through edit"))
    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=2),
            total_usage=UsageTotals(total_tokens=2),
        )
    )
    store.on_event(make_event("backend_text", message="second live line"))
    store.on_event(
        make_event(
            "backend_text",
            message="\n".join(
                [
                    "Implemented issue: Add TUI session state store",
                    "Branch: issue-40-tui-state-store",
                    "Changed files: abc123",
                    "Quality gates: pytest, ruff, mypy",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
        )
    )
    store.on_event(
        make_event(
            "backend_completed",
            status="completed",
            output_path=implementation_output,
            returncode=0,
            elapsed_seconds=7.5,
            final_report_present=True,
            total_usage=UsageTotals(total_tokens=5),
        )
    )
    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="completed",
            artifact_paths=(implementation_prompt, implementation_output),
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_done",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="review_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="started",
            artifact_paths=(review_prompt, review_output),
        )
    )
    store.on_event(
        make_event(
            "backend_text",
            message="\n".join(
                [
                    "Reviewed issue: Add TUI session state store",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        )
    )
    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=1),
            total_usage=UsageTotals(total_tokens=1),
        )
    )
    store.on_event(
        make_event(
            "backend_completed",
            status="completed",
            output_path=review_output,
            returncode=0,
            elapsed_seconds=2.0,
            final_report_present=True,
            total_usage=UsageTotals(total_tokens=1),
        )
    )
    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="completed",
            artifact_paths=(review_prompt, review_output),
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="review_done",
        )
    )

    task = store.state.tasks[0]

    assert task.status == "completed"
    assert task.implementation_report_text == "\n".join(
        [
            "Implemented issue: Add TUI session state store",
            "Branch: issue-40-tui-state-store",
            "Changed files: abc123",
            "Quality gates: pytest, ruff, mypy",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )
    assert task.review_report_text == "\n".join(
        [
            "Reviewed issue: Add TUI session state store",
            "Base commit: abc123",
            "Findings: none",
            "Review notes: none",
        ]
    )
    assert [stage.stage_name for stage in task.stages] == ["implementation", "review"]
    assert task.stages[0].status == "completed"
    assert task.stages[0].elapsed_seconds == 7.5
    assert task.stages[0].token_usage is not None
    assert task.stages[0].token_usage.total_tokens == 5
    assert task.stages[0].artifact_paths == (
        implementation_prompt,
        implementation_output,
    )
    assert task.stages[1].status == "completed"
    assert task.stages[1].elapsed_seconds == 2.0
    assert task.stages[1].token_usage is not None
    assert task.stages[1].token_usage.total_tokens == 1
    assert task.usage_totals.total_tokens == 6
    assert store.state.run_usage_totals.total_tokens == 6
    assert store.state.current_task_usage_totals.total_tokens == 6
    assert [entry.message for entry in task.progress_log] == [
        "Backend started: http://127.0.0.1:1234",
        "Step finished: plan",
        "thinking through edit",
    ]
    assert task.current_llm_response_text == task.review_report_text

    store.on_event(
        make_event(
            "issue_selected",
            iteration_number=2,
            issue_file=Path("/tmp/issues/041.md"),
            issue_title="Future task",
            status="selected",
        )
    )

    assert store.state.current_task_usage_totals.total_tokens == 0
    assert store.state.run_usage_totals.total_tokens == 6


def test_store_handles_interrupted_resumed_and_failed_stage_sequences() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/040.md")
    artifact = Path("/tmp/implementation-output.txt")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Add TUI session state store",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=12,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            iteration_number=1,
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            artifact_paths=(artifact,),
        )
    )
    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=4),
            total_usage=UsageTotals(total_tokens=4),
        )
    )
    store.on_event(
        make_event(
            "backend_completed",
            status="interrupted",
            output_path=artifact,
            returncode=130,
            elapsed_seconds=3.0,
            final_report_present=False,
            total_usage=UsageTotals(total_tokens=4),
        )
    )
    store.on_event(
        make_event(
            "interruption",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="interrupted",
            failure_category="interrupted",
            failure_message="interrupted during implementation",
            artifact_paths=(artifact,),
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="interrupted",
        )
    )

    interrupted_task = store.state.tasks[0]

    assert interrupted_task.status == "interrupted"
    assert interrupted_task.stages[0].status == "interrupted"
    assert interrupted_task.usage_totals.total_tokens == 4
    assert interrupted_task.stages[0].returncode == 130
    assert interrupted_task.stages[0].elapsed_seconds == 3.0

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_running",
            timestamp="2026-07-26T12:10:00+00:00",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            artifact_paths=(artifact,),
            timestamp="2026-07-26T12:10:01+00:00",
        )
    )

    resumed_stage = store.state.tasks[0].stages[0]

    assert store.state.tasks[0].status == "in_progress"
    assert store.state.tasks[0].failure_category is None
    assert store.state.tasks[0].failure_message is None
    assert store.state.tasks[0].finished_at is None
    assert resumed_stage.status == "in_progress"
    assert resumed_stage.failure_category is None
    assert resumed_stage.failure_message is None
    assert resumed_stage.finished_at is None
    assert resumed_stage.elapsed_seconds is None
    assert resumed_stage.returncode is None
    assert resumed_stage.token_usage is None
    assert resumed_stage.previous_attempt_usage_totals.total_tokens == 4

    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=7),
            total_usage=UsageTotals(total_tokens=7),
            timestamp="2026-07-26T12:10:02+00:00",
        )
    )

    assert store.state.run_usage_totals.total_tokens == 11
    assert store.state.current_task_usage_totals.total_tokens == 11
    store.on_event(
        make_event(
            "backend_completed",
            status="completed",
            output_path=artifact,
            returncode=0,
            elapsed_seconds=9.0,
            final_report_present=True,
            total_usage=UsageTotals(total_tokens=7),
            timestamp="2026-07-26T12:10:03+00:00",
        )
    )
    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="completed",
            artifact_paths=(artifact,),
            timestamp="2026-07-26T12:10:04+00:00",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_done",
            timestamp="2026-07-26T12:10:05+00:00",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="review_running",
            timestamp="2026-07-26T12:10:06+00:00",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            artifact_paths=(Path("/tmp/review-output.txt"),),
            timestamp="2026-07-26T12:10:07+00:00",
        )
    )
    store.on_event(
        make_event(
            "failure",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="failed",
            failure_category="validation_failed",
            failure_message="quality gate failed",
            artifact_paths=(Path("/tmp/review-output.txt"),),
            timestamp="2026-07-26T12:10:08+00:00",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="failed",
            timestamp="2026-07-26T12:10:09+00:00",
        )
    )

    task = store.state.tasks[0]

    assert task.status == "failed"
    assert len(task.stages) == 2
    assert task.stages[0].stage_name == "implementation"
    assert task.stages[0].status == "completed"
    assert task.stages[0].token_usage is not None
    assert task.stages[0].token_usage.total_tokens == 7
    assert task.stages[0].previous_attempt_usage_totals.total_tokens == 4
    assert task.stages[0].failure_category is None
    assert task.stages[0].failure_message is None
    assert task.stages[0].returncode == 0
    assert task.stages[0].elapsed_seconds == 9.0
    assert task.stages[1].stage_name == "review"
    assert task.stages[1].status == "failed"
    assert task.failure_category == "validation_failed"
    assert task.failure_message == "quality gate failed"
    assert store.state.run_usage_totals.total_tokens == 11
    assert store.state.current_task_usage_totals.total_tokens == 11


def test_store_replaces_incremental_live_stage_usage_without_double_counting() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/044.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Add dynamic TUI footer metrics",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=13,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Add dynamic TUI footer metrics",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add dynamic TUI footer metrics",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add dynamic TUI footer metrics",
            stage_name="implementation",
        )
    )

    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=3),
            total_usage=UsageTotals(total_tokens=3),
        )
    )
    store.on_event(
        make_event(
            "backend_tokens_updated",
            stage_usage=UsageTotals(total_tokens=5),
            total_usage=UsageTotals(total_tokens=5),
            timestamp="2026-07-26T12:00:01+00:00",
        )
    )

    task = store.state.tasks[0]

    assert task.stages[0].token_usage is not None
    assert task.stages[0].token_usage.total_tokens == 5
    assert task.usage_totals.total_tokens == 5
    assert store.state.run_usage_totals.total_tokens == 5
    assert store.state.current_task_usage_totals.total_tokens == 5


def test_store_keeps_bounded_progress_entries_with_backend_summaries() -> None:
    store = TuiSessionStateStore(max_live_messages=6)
    issue_file = Path("/tmp/issues/043.md")

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=issue_file,
                    issue_title="Show current task progress log",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=11,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Show current task progress log",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Show current task progress log",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Show current task progress log",
            stage_name="implementation",
        )
    )
    store.on_event(
        make_event(
            "backend_started",
            backend_url="http://127.0.0.1:1234",
        )
    )
    store.on_event(make_event("backend_text", message="visible assistant update"))
    store.on_event(
        make_event(
            "backend_thought",
            message="thinking step",
        )
    )
    store.on_event(
        make_event(
            "backend_tool_use",
            tool_name="bash",
            tool_title="Bash",
            tool_status="completed",
        )
    )
    store.on_event(make_event("backend_step_started"))
    store.on_event(make_event("backend_step_finished", step_reason="plan"))
    store.on_event(
        make_event(
            "backend_debug",
            message="raw line summary",
            raw_line='{"type":"task"}',
        )
    )

    task = store.state.tasks[0]

    assert [entry.message for entry in task.progress_log] == [
        "Backend started: http://127.0.0.1:1234",
        "thinking step",
        "Tool: Bash (bash) [completed]",
        "Step started",
        "Step finished: plan",
        "raw line summary",
    ]
    assert task.current_llm_response_text == "visible assistant update"
    assert [entry.event_type for entry in task.progress_log] == [
        "backend_started",
        "backend_thought",
        "backend_tool_use",
        "backend_step_started",
        "backend_step_finished",
        "backend_debug",
    ]


def test_todowrite_event_updates_agent_todos_without_replacing_activity() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/101.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Show todo list",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "backend_tool_use",
            tool_name="todowrite",
            tool_status="completed",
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
    )

    task = store.state.tasks[0]

    assert task.agent_todos == (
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
    )
    assert [entry.message for entry in task.progress_log] == [
        "Tool: todowrite (todowrite) [completed]"
    ]


def test_planned_task_refresh_preserves_tasks_without_duplicates() -> None:
    store = TuiSessionStateStore()
    active_issue = Path("/tmp/issues/040.md")
    completed_issue = Path("/tmp/issues/041.md")
    failed_issue = Path("/tmp/issues/042.md")
    interrupted_issue = Path("/tmp/issues/043.md")
    removed_issue = Path("/tmp/issues/044.md")
    new_issue = Path("/tmp/issues/045.md")

    store.state.tasks = [
        TuiTaskState(
            issue_file=active_issue,
            issue_title="Active issue",
            source_order=0,
            status="in_progress",
            machine_state="implementation_running",
        ),
        TuiTaskState(
            issue_file=completed_issue,
            issue_title="Completed issue",
            source_order=1,
            status="completed",
            machine_state="review_done",
        ),
        TuiTaskState(
            issue_file=failed_issue,
            issue_title="Failed issue",
            source_order=2,
            status="failed",
            machine_state="failed",
        ),
        TuiTaskState(
            issue_file=interrupted_issue,
            issue_title="Interrupted issue",
            source_order=3,
            status="interrupted",
            machine_state="interrupted",
        ),
        TuiTaskState(
            issue_file=removed_issue,
            issue_title="Removed todo issue",
            source_order=4,
            status="todo",
        ),
    ]

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=new_issue,
                    issue_title="New issue",
                    status="Open",
                    source_order=0,
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )

    assert [task.issue_file for task in store.state.tasks] == [
        new_issue,
        active_issue,
        completed_issue,
        failed_issue,
        interrupted_issue,
    ]
    assert [task.status for task in store.state.tasks] == [
        "todo",
        "in_progress",
        "completed",
        "failed",
        "interrupted",
    ]
    assert len({task.issue_file for task in store.state.tasks}) == len(
        store.state.tasks
    )


def test_store_hidden_step_events_do_not_consume_visible_progress_capacity() -> None:
    store = TuiSessionStateStore(max_live_messages=2)
    issue_file = Path("/tmp/issues/047.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            stage_name="implementation",
        )
    )
    store.on_event(
        make_event(
            "backend_started",
            backend_url="http://127.0.0.1:1234",
        )
    )
    store.on_event(make_event("backend_step_started"))
    store.on_event(make_event("backend_step_finished", step_reason="plan"))
    store.on_event(make_event("backend_thought", message="keep me visible"))

    task = store.state.tasks[0]

    assert [entry.event_type for entry in task.progress_log] == [
        "backend_started",
        "backend_step_started",
        "backend_step_finished",
        "backend_thought",
    ]
    assert [entry.message for entry in task.progress_log] == [
        "Backend started: http://127.0.0.1:1234",
        "Step started",
        "Step finished: plan",
        "keep me visible",
    ]


def test_store_keeps_hidden_step_events_bounded_during_long_runs() -> None:
    store = TuiSessionStateStore(max_live_messages=2)
    issue_file = Path("/tmp/issues/047.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Split TUI progress response, thoughts, and activity",
            stage_name="implementation",
        )
    )
    store.on_event(make_event("backend_thought", message="still visible"))
    store.on_event(make_event("backend_tool_use", tool_name="bash", tool_title="Bash"))

    for step_reason in ("plan", "edit", "verify"):
        store.on_event(make_event("backend_step_started"))
        store.on_event(make_event("backend_step_finished", step_reason=step_reason))

    task = store.state.tasks[0]

    assert [entry.event_type for entry in task.progress_log] == [
        "backend_thought",
        "backend_tool_use",
        "backend_step_started",
        "backend_step_finished",
        "backend_step_started",
        "backend_step_finished",
    ]
    assert [entry.message for entry in task.progress_log] == [
        "still visible",
        "Tool: Bash (bash)",
        "Step started",
        "Step finished: edit",
        "Step started",
        "Step finished: verify",
    ]


def test_store_preserves_persisted_backend_result_on_interrupted_stage_resume() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/040.md")
    artifact = Path("/tmp/implementation-output.txt")

    store.on_event(
        make_event(
            "issue_selected",
            iteration_number=1,
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            artifact_paths=(artifact,),
        )
    )
    store.on_event(
        make_event(
            "backend_completed",
            status="interrupted",
            output_path=artifact,
            returncode=130,
            elapsed_seconds=3.0,
            final_report_present=True,
            total_usage=UsageTotals(total_tokens=4),
        )
    )
    store.on_event(
        make_event(
            "interruption",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="interrupted",
            failure_category="interrupted",
            failure_message="interrupted during implementation",
            artifact_paths=(artifact,),
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="interrupted",
        )
    )

    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_running",
            timestamp="2026-07-26T12:10:00+00:00",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            artifact_paths=(artifact,),
            final_report_text="\n".join(
                [
                    "Implemented issue: Add TUI session state store",
                    "Branch: issue-40-tui-state-store",
                    "Changed files: abc123",
                    "Quality gates: pytest, ruff, mypy",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            reused_backend_result=True,
            timestamp="2026-07-26T12:10:01+00:00",
        )
    )

    resumed_stage = store.state.tasks[0].stages[0]

    assert resumed_stage.status == "in_progress"
    assert resumed_stage.failure_category is None
    assert resumed_stage.failure_message is None
    assert resumed_stage.finished_at is None
    assert resumed_stage.token_usage is not None
    assert resumed_stage.token_usage.total_tokens == 4
    assert resumed_stage.elapsed_seconds == 3.0
    assert resumed_stage.returncode == 130
    assert resumed_stage.final_report_present is True
    assert resumed_stage.previous_attempt_usage_totals.total_tokens == 0
    assert store.state.tasks[0].implementation_report_text == "\n".join(
        [
            "Implemented issue: Add TUI session state store",
            "Branch: issue-40-tui-state-store",
            "Changed files: abc123",
            "Quality gates: pytest, ruff, mypy",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )

    store.on_event(
        make_event(
            "stage_finished",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="completed",
            artifact_paths=(artifact,),
            timestamp="2026-07-26T12:10:02+00:00",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="implementation",
            status="implementation_done",
            timestamp="2026-07-26T12:10:03+00:00",
        )
    )

    assert store.state.tasks[0].stages[0].status == "completed"
    assert store.state.run_usage_totals.total_tokens == 4
    assert store.state.current_task_usage_totals.total_tokens == 4


def test_store_restores_review_report_from_persisted_backend_result_on_resume() -> None:
    store = TuiSessionStateStore()
    issue_file = Path("/tmp/issues/040.md")
    artifact = Path("/tmp/review-output.txt")

    store.on_event(
        make_event(
            "issue_selected",
            iteration_number=1,
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            status="review_running",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=issue_file,
            issue_title="Add TUI session state store",
            stage_name="review",
            artifact_paths=(artifact,),
            final_report_text="\n".join(
                [
                    "Reviewed issue: Add TUI session state store",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
            reused_backend_result=True,
        )
    )

    assert store.state.tasks[0].review_report_text == "\n".join(
        [
            "Reviewed issue: Add TUI session state store",
            "Base commit: abc123",
            "Findings: none",
            "Review notes: none",
        ]
    )


def test_provider_identity_preserves_task_across_planned_refreshes() -> None:
    store = TuiSessionStateStore()
    remote_workfile = Path("/tmp/artifacts/workfiles/github-94.md")

    store.on_event(
        make_event(
            "issue_selected",
            issue_file=remote_workfile,
            workfile_path=remote_workfile,
            issue_title="Duplicate remote title",
            provider_name="github",
            provider_issue_id="github:acme/widgets#94",
            provider_issue_ref="acme/widgets#94",
            source_label="GitHub acme/widgets#94",
            status="selected",
        )
    )
    store.on_event(
        make_event(
            "stage_started",
            issue_file=remote_workfile,
            workfile_path=remote_workfile,
            issue_title="Duplicate remote title",
            provider_name="github",
            provider_issue_id="github:acme/widgets#94",
            provider_issue_ref="acme/widgets#94",
            source_label="GitHub acme/widgets#94",
            stage_name="implementation",
        )
    )

    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/provider/github-94.source"),
                    workfile_path=remote_workfile,
                    issue_title="Duplicate remote title",
                    status="Open",
                    source_order=0,
                    provider_name="github",
                    provider_issue_id="github:acme/widgets#94",
                    provider_issue_ref="acme/widgets#94",
                    source_label="GitHub acme/widgets#94",
                    acceptance_completed=1,
                    acceptance_total=2,
                ),
            ),
        )
    )

    assert len(store.state.tasks) == 1
    task = store.state.tasks[0]
    assert task.provider_issue_id == "github:acme/widgets#94"
    assert task.workfile_path == remote_workfile
    assert task.status == "in_progress"
    assert task.current_stage_name == "implementation"
    assert task.acceptance_completed == 1
    assert task.acceptance_total == 2


def test_provider_identity_keeps_duplicate_remote_titles_distinct() -> None:
    store = TuiSessionStateStore()
    store.on_event(
        make_event(
            "planned_task_snapshot_available",
            planned_tasks=(
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/provider/github-94.source"),
                    workfile_path=Path("/tmp/artifacts/workfiles/github-94.md"),
                    issue_title="Duplicate remote title",
                    status="Open",
                    source_order=0,
                    provider_name="github",
                    provider_issue_id="github:acme/widgets#94",
                    provider_issue_ref="acme/widgets#94",
                    source_label="GitHub acme/widgets#94",
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
                PlannedTaskObserverEntry(
                    issue_file=Path("/tmp/provider/github-95.source"),
                    workfile_path=Path("/tmp/artifacts/workfiles/github-95.md"),
                    issue_title="Duplicate remote title",
                    status="Open",
                    source_order=1,
                    provider_name="github",
                    provider_issue_id="github:acme/widgets#95",
                    provider_issue_ref="acme/widgets#95",
                    source_label="GitHub acme/widgets#95",
                    acceptance_completed=0,
                    acceptance_total=1,
                ),
            ),
        )
    )
    store.on_event(
        make_event(
            "issue_state_changed",
            issue_file=Path("/tmp/artifacts/workfiles/github-95.md"),
            workfile_path=Path("/tmp/artifacts/workfiles/github-95.md"),
            issue_title="Duplicate remote title",
            provider_name="github",
            provider_issue_id="github:acme/widgets#95",
            provider_issue_ref="acme/widgets#95",
            source_label="GitHub acme/widgets#95",
            status="implementation_running",
        )
    )

    assert len(store.state.tasks) == 2
    assert [task.status for task in store.state.tasks] == ["todo", "in_progress"]
    assert store.state.tasks[1].provider_issue_id == "github:acme/widgets#95"


def test_hydrate_provider_manifest_prefers_workfile_for_acceptance_refresh(
    tmp_path: Path,
) -> None:
    store = TuiSessionStateStore()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    source_file = tmp_path / "provider" / "github-94.source"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("source ticket body\n", encoding="utf-8")
    workfile = artifact_dir / "workfiles" / "github-94.md"
    workfile.parent.mkdir(parents=True)
    workfile.write_text(
        "# Issue 94: Remote provider issue\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Refresh from workfile\n"
        "  - [ ] Keep local edits visible\n",
        encoding="utf-8",
    )

    store.hydrate_from_manifest(
        manifest_data={
            "run_id": "run-remote-94",
            "status": "running",
            "selected_issues": [
                {
                    "issue_file": str(source_file),
                    "workfile_path": "workfiles/github-94.md",
                    "execution_issue_file": "workfiles/github-94.md",
                    "issue_title": "Remote provider issue",
                    "issue_heading": "# Issue 94: Remote provider issue",
                    "provider_name": "github",
                    "provider_issue_id": "github:acme/widgets#94",
                    "provider_issue_ref": "acme/widgets#94",
                    "source_label": "GitHub acme/widgets#94",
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
        artifact_dir=artifact_dir,
    )

    task = store.state.tasks[0]
    assert task.provider_issue_id == "github:acme/widgets#94"
    assert task.source_label == "GitHub acme/widgets#94"
    assert task.workfile_path == workfile
    assert task.acceptance_criteria_items == (
        AcceptanceCriterionItem(text="Refresh from workfile", checked=True),
        AcceptanceCriterionItem(text="Keep local edits visible", checked=False),
    )
