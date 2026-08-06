from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from jeeves_core.core.observer import HarnessObserver
from jeeves_core.core.reports import UsageTotals


@dataclass(frozen=True)
class AgentRequest:
    prompt: str
    report_prefixes: tuple[str, ...]
    output_file: Path
    model: str | None = None
    cwd: Path = field(default_factory=Path.cwd)
    timeline_event_recorder: Callable[[str, dict[str, object]], None] | None = None
    observer: HarnessObserver | None = None


@dataclass(frozen=True)
class AgentResult:
    returncode: int
    report: str | None
    usage: UsageTotals
    elapsed_seconds: float


class AgentBackend(Protocol):
    def run(self, request: AgentRequest) -> AgentResult: ...
