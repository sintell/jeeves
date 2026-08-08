from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AtomicIssueManifest:
    atomic_task_id: str
    order: int
    title: str
    issue_file: Path
    body_workfile_path: Path | None
    acceptance_state: tuple[dict[str, object], ...] = ()
    current_cycle: int = 1
    max_cycles: int = 1
    pipeline_cursor: dict[str, object] | None = None
    stage_records: tuple[dict[str, object], ...] = ()
    commit_metadata: dict[str, object | None] = field(default_factory=dict)


@dataclass(frozen=True)
class IssueGroupManifest:
    group_id: str
    parent_issue_id: str
    parent_issue_file: Path
    parent_issue_title: str
    provider_type: str
    provider_issue_id: str | None
    current_atomic_task_id: str
    atomic_tasks: tuple[AtomicIssueManifest, ...]
