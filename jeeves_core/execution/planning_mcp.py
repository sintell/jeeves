from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Protocol, cast

from mcp.server.mcpserver import MCPServer

from jeeves_core.execution.acceptance_mcp import LocalHttpMcpRuntime
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    bootstrap_acceptance_criteria_records,
)
from jeeves_core.issues.parsing import parse_issue_sections_text
from jeeves_core.persistence.manifest_codec import (
    serialize_acceptance_criteria_items,
    serialize_acceptance_records,
)
from jeeves_core.persistence.run_manifest import TASK_OWNED_FIELDS, RunManifest


def _slug(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._").lower()
    return safe[:48] or "task"


def _task_id(group_id: str, order: int, title: str) -> str:
    digest = hashlib.sha1(f"{group_id}:{order}:{title}".encode("utf-8")).hexdigest()
    return f"{group_id}-task-{digest[:8]}"


def _task_payload(task_entry: dict[str, object]) -> dict[str, object]:
    body = task_entry.get("body")
    if not isinstance(body, str):
        body = None
    return {
        "id": task_entry.get("atomic_task_id"),
        "order": task_entry.get("order"),
        "title": task_entry.get("issue_title"),
        "body": body,
        "issue_file": task_entry.get("issue_file"),
        "original_issue_file": task_entry.get("original_issue_file"),
        "execution_issue_file": task_entry.get("execution_issue_file"),
        "issue_source_ref": task_entry.get("issue_source_ref"),
        "provider_name": task_entry.get("provider_name"),
        "provider_issue_id": task_entry.get("provider_issue_id"),
        "provider_issue_ref": task_entry.get("provider_issue_ref"),
        "source_label": task_entry.get("source_label"),
        "workfile": task_entry.get("body_workfile_path"),
        "rationale": task_entry.get("planning_rationale"),
        "acceptance": task_entry.get("acceptance_criteria_items", []),
    }


def _int_value(value: object, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float, str)):
        return int(value)
    return default


def _acceptance_items(values: list[str] | None) -> tuple[AcceptanceCriterionItem, ...]:
    if values is None:
        return ()
    return tuple(
        AcceptanceCriterionItem(text=value.strip(), checked=False)
        for value in values
        if value.strip()
    )


def _issue_acceptance_items(issue_text: str) -> tuple[AcceptanceCriterionItem, ...]:
    sections = parse_issue_sections_text(issue_text)
    if not sections:
        return ()
    return sections[0].acceptance_criteria_items


def _render_task_workfile(
    *,
    title: str,
    body: str,
    rationale: str,
    acceptance_items: tuple[AcceptanceCriterionItem, ...],
) -> str:
    lines = [f"# {title}", "", body.strip()]
    if rationale.strip():
        lines.extend(["", f"- **Planning rationale**: {rationale.strip()}"])
    lines.extend(["", "- **Acceptance criteria**:"])
    if acceptance_items:
        lines.extend(f"  - [ ] {item.text}" for item in acceptance_items)
    else:
        lines.append("  - [ ] Complete planned task.")
    return "\n".join(lines).rstrip() + "\n"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ManifestPlanningStateService:
    def __init__(
        self, manifest: RunManifest, issue_index: int, issue_text: str
    ) -> None:
        self._manifest = manifest
        self._issue_index = issue_index
        self._issue_text = issue_text

    def list(self) -> dict[str, object]:
        group = self._group_entry()
        tasks = self._task_entries(group)
        return {
            "planned": group.get("planning_decision") is not None,
            "tasks": [_task_payload(task) for task in tasks],
        }

    def keep_single(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        rationale: str = "Already atomic.",
        acceptance_criteria: List[str] | None = None,
    ) -> dict[str, object]:
        issue_entry = self._issue_entry()
        group = self._group_entry()
        task_title = title or str(
            group.get("parent_issue_title") or issue_entry["issue_title"]
        )
        task = self._build_task_entry(
            order=1,
            title=task_title,
            body=body or self._issue_text,
            rationale=rationale,
            acceptance_items=(
                _acceptance_items(acceptance_criteria)
                or _issue_acceptance_items(self._issue_text)
            ),
            atomic_task_id=str(group.get("parent_issue_id") or issue_entry["issue_id"]),
            workfile_path=self._parent_workfile_path(issue_entry),
            preserve_history=True,
        )
        group["planning_decision"] = "single"
        self._manifest.replace_issue_group_atomic_tasks(self._issue_index, [task])
        return _task_payload(task)

    def register_task(
        self,
        *,
        title: str,
        body: str,
        rationale: str,
        acceptance_criteria: List[str],
        order: int | None = None,
        task_id: str | None = None,
        workfile_path: str | None = None,
    ) -> dict[str, object]:
        if not title.strip() or not body.strip() or not acceptance_criteria:
            raise ValueError("task title, body, and acceptance criteria are required")
        issue_entry = self._issue_entry()
        group = self._group_entry()
        tasks: List[dict[str, object]] = (
            [] if group.get("planning_decision") is None else self._task_entries(group)
        )
        next_order = order or self._next_order(tasks)
        atomic_task_id = task_id or _task_id(str(group["group_id"]), next_order, title)
        task = self._build_task_entry(
            order=next_order,
            title=title,
            body=body,
            rationale=rationale,
            acceptance_items=_acceptance_items(acceptance_criteria),
            atomic_task_id=atomic_task_id,
            workfile_path=self._materialized_workfile_path(
                order=next_order,
                title=title,
                requested=workfile_path,
            ),
            preserve_history=False,
        )
        kept = [
            existing
            for existing in tasks
            if existing.get("atomic_task_id") != atomic_task_id
            and not (
                existing.get("order") == next_order
                and existing.get("issue_title") == title
            )
        ]
        parent_task_id = str(group.get("parent_issue_id") or issue_entry["issue_id"])
        if atomic_task_id != parent_task_id:
            kept = [
                existing
                for existing in kept
                if existing.get("atomic_task_id") != parent_task_id
            ]
        kept.append(task)
        group["planning_decision"] = "split"
        self._manifest.replace_issue_group_atomic_tasks(self._issue_index, kept)
        return _task_payload(task)

    def update_task(
        self,
        *,
        task_id: str,
        title: str | None = None,
        body: str | None = None,
        rationale: str | None = None,
        acceptance_criteria: List[str] | None = None,
        order: int | None = None,
    ) -> dict[str, object]:
        tasks = self._task_entries(self._group_entry())
        updated: List[dict[str, object]] = []
        result: dict[str, object] | None = None
        for task in tasks:
            if task.get("atomic_task_id") != task_id:
                updated.append(task)
                continue
            next_title = title or str(task.get("issue_title") or "")
            next_body = body or self._read_task_body(task)
            next_rationale = rationale if rationale is not None else str(
                task.get("planning_rationale") or ""
            )
            next_acceptance = (
                _acceptance_items(acceptance_criteria)
                if acceptance_criteria is not None
                else _issue_acceptance_items(self._read_task_body(task))
            )
            next_task = self._build_task_entry(
                order=order or _int_value(task.get("order"), 1),
                title=next_title,
                body=next_body,
                rationale=next_rationale,
                acceptance_items=next_acceptance,
                atomic_task_id=task_id,
                workfile_path=Path(str(task.get("body_workfile_path") or "")),
                preserve_history=True,
            )
            updated.append(next_task)
            result = _task_payload(next_task)
        if result is None:
            raise ValueError(f"planned task not found: {task_id}")
        self._manifest.replace_issue_group_atomic_tasks(self._issue_index, updated)
        return result

    def drop_task(self, *, task_id: str) -> dict[str, object]:
        tasks = self._task_entries(self._group_entry())
        kept = [task for task in tasks if task.get("atomic_task_id") != task_id]
        dropped = len(kept) != len(tasks)
        if not dropped:
            raise ValueError(f"planned task not found: {task_id}")
        if not kept:
            raise ValueError("cannot drop the last planned task")
        self._manifest.replace_issue_group_atomic_tasks(self._issue_index, kept)
        return {"dropped": task_id, "remaining": len(kept)}

    def _issue_entry(self) -> dict[str, object]:
        return self._manifest.selected_issues[self._issue_index]

    def _group_entry(self) -> dict[str, object]:
        issue_entry = self._issue_entry()
        group = issue_entry.get("issue_group")
        if not isinstance(group, dict):
            self._manifest.issue_group_model(self._issue_index)
            group = issue_entry.get("issue_group")
        elif group.get("atomic_tasks") is None or group.get("atomic_tasks") == []:
            self._manifest.issue_group_model(self._issue_index)
            group = issue_entry.get("issue_group")
        if not isinstance(group, dict):
            raise TypeError("manifest selected issue is missing issue group")
        return group

    @staticmethod
    def _task_entries(group: dict[str, object]) -> List[dict[str, object]]:
        tasks = group.get("atomic_tasks")
        if not isinstance(tasks, list):
            return []
        return [task for task in tasks if isinstance(task, dict)]

    @staticmethod
    def _next_order(tasks: List[dict[str, object]]) -> int:
        orders = [_int_value(task.get("order"), 0) for task in tasks]
        return max(orders, default=0) + 1

    def _parent_workfile_path(self, issue_entry: dict[str, object]) -> Path:
        value = issue_entry.get("workfile_path") or issue_entry.get("issue_file")
        return Path(str(value))

    def _materialized_workfile_path(
        self, *, order: int, title: str, requested: str | None
    ) -> Path:
        group_id = _slug(str(self._group_entry()["group_id"]))
        default_path = (
            Path("issue-workfiles") / group_id / f"{order:03d}-{_slug(title)}.md"
        )
        if not requested:
            return default_path
        requested_path = Path(requested)
        resolved_requested = self._resolve_workfile_path(requested_path)
        issue_workfiles_root = (
            self._manifest.artifact_dir / "issue-workfiles"
        ).resolve()
        try:
            resolved_requested.resolve().relative_to(issue_workfiles_root)
        except (OSError, ValueError):
            return default_path
        return requested_path

    def _build_task_entry(
        self,
        *,
        order: int,
        title: str,
        body: str,
        rationale: str,
        acceptance_items: tuple[AcceptanceCriterionItem, ...],
        atomic_task_id: str,
        workfile_path: Path,
        preserve_history: bool,
    ) -> dict[str, object]:
        issue_entry = self._issue_entry()
        path = self._resolve_workfile_path(workfile_path)
        if not preserve_history or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                _render_task_workfile(
                    title=title,
                    body=body,
                    rationale=rationale,
                    acceptance_items=acceptance_items,
                ),
                encoding="utf-8",
            )
        stored_path = self._manifest.relative_artifact_path(path)
        records = bootstrap_acceptance_criteria_records(
            acceptance_items,
            origin="model_update",
            issue_status=cast(str | None, issue_entry.get("acceptance_issue_status")),
        )
        task = {
            field_name: issue_entry.get(field_name)
            for field_name in TASK_OWNED_FIELDS
            if field_name in issue_entry
        }
        task.update(
            {
                "atomic_task_id": atomic_task_id,
                "order": order,
                "issue_file": stored_path,
                "execution_issue_file": stored_path,
                "issue_title": title,
                "body": body,
                "body_workfile_path": stored_path,
                "workfile_path": stored_path,
                "acceptance_state": serialize_acceptance_records(records),
                "acceptance_criteria_items": serialize_acceptance_criteria_items(
                    acceptance_items
                ),
                "source_acceptance_criteria_items": serialize_acceptance_criteria_items(
                    acceptance_items
                ),
                "current_issue_cycle": 1,
                "remaining_issue_cycles": max(
                    _int_value(issue_entry.get("max_issue_cycles"), 1) - 1,
                    0,
                ),
                "initial_state": "selected",
                "current_state": "selected",
                "final_state": None,
                "status_history": [
                    {
                        "state": "selected",
                        "machine_status": "selected",
                        "recorded_at": _utc_now(),
                    }
                ],
                "post_review_action": None,
                "post_review_target_cycle": None,
                "planning_rationale": rationale,
                "commit_metadata": {
                    "commit_hash": None,
                    "commit_branch": None,
                    "commit_changed_files": [],
                    "commit_message": None,
                    "commit_artifact_paths": {},
                },
            }
        )
        if not preserve_history:
            task.update(
                {
                    "pipeline_cursor": None,
                    "stages": [],
                    "budget_checks": [],
                    "quality_gates": [],
                    "postconditions": [],
                    "implementation_changed_files": [],
                    "implementation_branch": None,
                    "implementation_commit": None,
                    "implementation_work_summary": None,
                    "review_status": None,
                    "review_skip_reason": None,
                    "review_commit": None,
                    "commit_hash": None,
                    "commit_branch": None,
                    "commit_changed_files": [],
                    "commit_message": None,
                    "commit_artifact_paths": {},
                    "failure_category": None,
                    "failure_message": None,
                }
            )
        return task

    def _resolve_workfile_path(self, path: Path) -> Path:
        if path.is_absolute():
            return path
        return self._manifest.artifact_dir / path

    def _read_task_body(self, task: dict[str, object]) -> str:
        path = self._resolve_workfile_path(
            Path(str(task.get("body_workfile_path") or ""))
        )
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""


class PlanningStateService(Protocol):
    def list(self) -> dict[str, object]: ...

    def keep_single(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        rationale: str = "Already atomic.",
        acceptance_criteria: List[str] | None = None,
    ) -> dict[str, object]: ...

    def register_task(
        self,
        *,
        title: str,
        body: str,
        rationale: str,
        acceptance_criteria: List[str],
        order: int | None = None,
        task_id: str | None = None,
        workfile_path: str | None = None,
    ) -> dict[str, object]: ...

    def update_task(
        self,
        *,
        task_id: str,
        title: str | None = None,
        body: str | None = None,
        rationale: str | None = None,
        acceptance_criteria: List[str] | None = None,
        order: int | None = None,
    ) -> dict[str, object]: ...

    def drop_task(self, *, task_id: str) -> dict[str, object]: ...


class RoutedPlanningStateService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._service: ManifestPlanningStateService | None = None

    def set_context(
        self, manifest: RunManifest, issue_index: int, issue_text: str
    ) -> None:
        with self._lock:
            self._service = ManifestPlanningStateService(
                manifest,
                issue_index,
                issue_text,
            )

    def list(self) -> dict[str, object]:
        with self._lock:
            return self._active().list()

    def keep_single(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        rationale: str = "Already atomic.",
        acceptance_criteria: List[str] | None = None,
    ) -> dict[str, object]:
        with self._lock:
            return self._active().keep_single(
                title=title,
                body=body,
                rationale=rationale,
                acceptance_criteria=acceptance_criteria,
            )

    def register_task(
        self,
        *,
        title: str,
        body: str,
        rationale: str,
        acceptance_criteria: List[str],
        order: int | None = None,
        task_id: str | None = None,
        workfile_path: str | None = None,
    ) -> dict[str, object]:
        with self._lock:
            return self._active().register_task(
                title=title,
                body=body,
                rationale=rationale,
                acceptance_criteria=acceptance_criteria,
                order=order,
                task_id=task_id,
                workfile_path=workfile_path,
            )

    def update_task(
        self,
        *,
        task_id: str,
        title: str | None = None,
        body: str | None = None,
        rationale: str | None = None,
        acceptance_criteria: List[str] | None = None,
        order: int | None = None,
    ) -> dict[str, object]:
        with self._lock:
            return self._active().update_task(
                task_id=task_id,
                title=title,
                body=body,
                rationale=rationale,
                acceptance_criteria=acceptance_criteria,
                order=order,
            )

    def drop_task(self, *, task_id: str) -> dict[str, object]:
        with self._lock:
            return self._active().drop_task(task_id=task_id)

    def _active(self) -> ManifestPlanningStateService:
        if self._service is None:
            raise RuntimeError("planning MCP context is not active")
        return self._service


def build_planning_mcp_server(service: PlanningStateService) -> MCPServer[Any]:
    server: MCPServer[Any] = MCPServer(
        name="planning",
        title="Jeeves planning state",
        instructions="Compact planning tools backed by persisted issue groups.",
    )

    @server.tool(name="list_tasks", description="List planned atomic tasks.")
    def list_tasks() -> dict[str, object]:
        return service.list()

    @server.tool(name="keep_single", description="Keep parent as one atomic task.")
    def keep_single(
        title: str | None = None,
        body: str | None = None,
        rationale: str = "Already atomic.",
        acceptance_criteria: list[str] | None = None,
    ) -> dict[str, object]:
        return service.keep_single(
            title=title,
            body=body,
            rationale=rationale,
            acceptance_criteria=acceptance_criteria,
        )

    @server.tool(name="register_task", description="Register or replace atomic task.")
    def register_task(
        title: str,
        body: str,
        rationale: str,
        acceptance_criteria: list[str],
        order: int | None = None,
        task_id: str | None = None,
        workfile_path: str | None = None,
    ) -> dict[str, object]:
        return service.register_task(
            title=title,
            body=body,
            rationale=rationale,
            acceptance_criteria=acceptance_criteria,
            order=order,
            task_id=task_id,
            workfile_path=workfile_path,
        )

    @server.tool(name="update_task", description="Update existing planned task.")
    def update_task(
        task_id: str,
        title: str | None = None,
        body: str | None = None,
        rationale: str | None = None,
        acceptance_criteria: list[str] | None = None,
        order: int | None = None,
    ) -> dict[str, object]:
        return service.update_task(
            task_id=task_id,
            title=title,
            body=body,
            rationale=rationale,
            acceptance_criteria=acceptance_criteria,
            order=order,
        )

    @server.tool(name="drop_task", description="Drop planned atomic task.")
    def drop_task(task_id: str) -> dict[str, object]:
        return service.drop_task(task_id=task_id)

    return server


@contextmanager
def start_planning_mcp_runtime(
    manifest: RunManifest,
    issue_index: int,
    issue_text: str,
) -> Iterator[LocalHttpMcpRuntime]:
    runtime = LocalHttpMcpRuntime(
        build_planning_mcp_server(
            ManifestPlanningStateService(manifest, issue_index, issue_text)
        )
    )
    runtime.start()
    try:
        yield runtime
    finally:
        runtime.stop()
