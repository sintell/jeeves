from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
)

HarnessEventType = Literal[
    "session_started",
    "session_waiting",
    "planned_task_snapshot_available",
    "issue_selected",
    "issue_state_changed",
    "stage_started",
    "stage_finished",
    "budget_checked",
    "backend_started",
    "backend_text",
    "backend_thought",
    "backend_tool_use",
    "backend_step_started",
    "backend_step_finished",
    "backend_tokens_updated",
    "backend_debug",
    "backend_completed",
    "failure",
    "interruption",
    "session_finished",
]


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class AgentTodoItem:
    content: str
    status: str | None = None
    priority: str | None = None


@dataclass(frozen=True)
class PlannedTaskObserverEntry:
    issue_file: Path
    issue_title: str
    status: str | None
    source_order: int
    acceptance_completed: int
    acceptance_total: int
    issue_heading: str | None = None
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...] = ()
    acceptance_records: tuple[AcceptanceCriterionRecord, ...] = ()
    has_persisted_acceptance_state: bool = False
    acceptance_issue_status: str | None = None
    current_issue_cycle: int | None = None
    max_issue_cycles: int | None = None
    remaining_issue_cycles: int | None = None
    post_review_action: str | None = None
    post_review_target_cycle: int | None = None
    parent_issue_id: str | None = None
    parent_issue_title: str | None = None
    atomic_task_id: str | None = None
    atomic_task_title: str | None = None


@dataclass(frozen=True)
class HarnessEvent:
    event_type: HarnessEventType
    timestamp: str
    run_id: str | None = None
    iteration_number: int | None = None
    issue_file: Path | None = None
    original_issue_file: Path | None = None
    execution_issue_file: Path | None = None
    issue_work_context: IssueWorkContext | None = None
    issue_title: str | None = None
    issue_heading: str | None = None
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None
    stage_name: str | None = None
    status: str | None = None
    artifact_paths: tuple[Path, ...] = ()
    failure_category: str | None = None
    failure_message: str | None = None
    budget_timing: str | None = None
    budget_scope: str | None = None
    budget_metric: str | None = None
    budget_observed: int | float | None = None
    budget_limit: int | float | None = None
    backend_url: str | None = None
    output_path: Path | None = None
    message: str | None = None
    raw_line: str | None = None
    tool_name: str | None = None
    tool_title: str | None = None
    tool_status: str | None = None
    agent_todos: tuple[AgentTodoItem, ...] = ()
    step_reason: str | None = None
    stage_usage: UsageTotals | None = None
    total_usage: UsageTotals | None = None
    returncode: int | None = None
    elapsed_seconds: float | None = None
    final_report_present: bool | None = None
    final_report_text: str | None = None
    reused_backend_result: bool | None = None
    planned_tasks: tuple[PlannedTaskObserverEntry, ...] = ()


class HarnessObserver(Protocol):
    def on_event(self, event: HarnessEvent) -> None: ...


class NoOpHarnessObserver:
    def on_event(self, event: HarnessEvent) -> None:
        del event


NO_OP_HARNESS_OBSERVER: HarnessObserver = NoOpHarnessObserver()


class ObserverDispatchError(RuntimeError):
    def __init__(
        self, event_type: str, issue_title: str | None, stage_name: str | None
    ) -> None:
        self.event_type = event_type
        self.issue_title = issue_title
        self.stage_name = stage_name
        super().__init__(str(self))

    def __str__(self) -> str:
        parts = [f"observer callback failed for event {self.event_type}"]
        if self.issue_title is not None:
            parts.append(f"issue {self.issue_title!r}")
        if self.stage_name is not None:
            parts.append(f"stage {self.stage_name}")
        return " while handling ".join(parts)


def emit_observer_event(observer: HarnessObserver, event: HarnessEvent) -> None:
    try:
        observer.on_event(event)
    except Exception as error:  # pragma: no cover - caller tests classification path
        raise ObserverDispatchError(
            event_type=event.event_type,
            issue_title=event.issue_title,
            stage_name=event.stage_name,
        ) from error
