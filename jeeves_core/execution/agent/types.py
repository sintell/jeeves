from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from jeeves_core.core.budgets import BudgetDecision
from jeeves_core.core.config import BudgetConfig
from jeeves_core.core.observer import HarnessObserver
from jeeves_core.core.reports import UsageTotals

AgentServerContext = Literal["default", "planning"]


@dataclass(frozen=True)
class LiveBudgetContext:
    budgets: BudgetConfig
    prior_run_usage: UsageTotals
    record_budget_check: Callable[[BudgetDecision], None]
    run_id: str | None = None
    iteration_number: int | None = None
    issue_file: Path | None = None
    issue_title: str | None = None
    stage_name: str | None = None


@dataclass(frozen=True)
class AgentRequest:
    prompt: str
    report_prefixes: tuple[str, ...]
    output_file: Path
    model: str | None = None
    cwd: Path = field(default_factory=Path.cwd)
    timeline_event_recorder: Callable[[str, dict[str, object]], None] | None = None
    observer: HarnessObserver | None = None
    live_budget: LiveBudgetContext | None = None
    server_context: AgentServerContext = "default"


@dataclass(frozen=True)
class AgentResult:
    returncode: int
    report: str | None
    usage: UsageTotals
    elapsed_seconds: float


class AgentBackend(Protocol):
    def run(self, request: AgentRequest) -> AgentResult: ...
