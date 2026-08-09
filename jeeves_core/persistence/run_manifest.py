from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jeeves_core.core.config_schema import (
    IssueSourceConfig,
    OpenCodeConfig,
    PullRequestProviderConfig,
)
from jeeves_core.core.redaction import Redactor, build_redactor
from jeeves_core.core.reports import ImplementationReport, ReviewReport, UsageTotals
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    acceptance_criteria_items_from_mapping_list,
    acceptance_origin_for_provider_type,
    active_acceptance_criteria_items,
    bootstrap_acceptance_criteria_records,
    manifest_acceptance_criteria_records,
    reconcile_acceptance_criteria_records,
)
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    issue_provider_ref_to_dict,
)
from jeeves_core.issues.locks import IssueLockLease
from jeeves_core.persistence.issue_groups import (
    AtomicIssueManifest,
    IssueGroupManifest,
)
from jeeves_core.persistence.manifest_codec import (
    serialize_acceptance_criteria_items,
    serialize_acceptance_records,
    serialize_issue_source_config,
    serialize_opencode_config,
    serialize_pull_request_provider_config,
)
from jeeves_core.persistence.stage_artifacts import StageArtifactStore
from jeeves_core.persistence.stage_recovery_summary import (
    build_stage_recovery_summary,
    write_stage_recovery_summary,
)
from jeeves_core.persistence.stage_usage_summary import write_stage_usage_summary
from jeeves_core.persistence.timeline import TimelineWriter

if TYPE_CHECKING:
    from jeeves_core.core.budgets import BudgetDecision


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def issue_machine_status(state: str) -> str:
    return {
        "selected": "selected",
        "planning_running": "in_progress",
        "planning_done": "completed",
        "implementation_running": "in_progress",
        "implementation_done": "completed",
        "quality_gates_running": "in_progress",
        "quality_gates_done": "completed",
        "review_skipped": "completed",
        "review_running": "in_progress",
        "review_done": "reviewed",
        "commit_running": "in_progress",
        "commit_done": "completed",
        "failed": "failed",
        "interrupted": "interrupted",
    }.get(state, state)


TASK_OWNED_FIELDS = {
    "issue_file",
    "original_issue_file",
    "execution_issue_file",
    "issue_source_ref",
    "issue_title",
    "provider_name",
    "provider_issue_id",
    "provider_issue_ref",
    "source_label",
    "selected_branch",
    "selected_commit",
    "base_branch",
    "base_commit",
    "base_worktree_status",
    "initial_state",
    "current_state",
    "final_state",
    "status_history",
    "implementation_changed_files",
    "current_issue_cycle",
    "max_issue_cycles",
    "remaining_issue_cycles",
    "pipeline_cursor",
    "post_review_action",
    "post_review_target_cycle",
    "workfile_path",
    "acceptance_state",
    "acceptance_criteria_items",
    "source_acceptance_criteria_items",
    "acceptance_issue_status",
    "implementation_branch",
    "implementation_commit",
    "implementation_work_summary",
    "review_status",
    "review_skip_reason",
    "review_commit",
    "commit_hash",
    "commit_branch",
    "commit_changed_files",
    "commit_message",
    "commit_artifact_paths",
    "postconditions",
    "failure_category",
    "failure_message",
    "budget_checks",
    "quality_gates",
    "stages",
}


@dataclass(frozen=True)
class PersistedStageBackendResult:
    attempt_number: int
    attempt_dir: Path
    prompt_snapshot: Path
    raw_output: Path
    returncode: int
    final_report_text: str
    usage: UsageTotals
    elapsed_seconds: float


@dataclass(frozen=True)
class PersistedPipelineCursor:
    issue_id: str
    group_id: str
    atomic_task_id: str
    issue_file: str | None
    cycle_number: int
    stage_name: str
    status: str
    attempt_number: int


class RunManifest:
    def __init__(
        self,
        artifact_dir: Path,
        *,
        cwd: Path,
        execution_cwd: Path | None = None,
        command_line_inputs: list[str],
        repository_root: Path | None = None,
        worktree_path: Path | None = None,
        worktree_branch: str | None = None,
        worktree_cleanup: bool = False,
        redactor: Redactor | None = None,
    ) -> None:
        self._artifact_dir = artifact_dir.resolve()
        self.path = artifact_dir / "run-manifest.json"
        self._redactor = redactor or build_redactor()
        self._timeline = TimelineWriter(
            artifact_dir / "event-timeline.jsonl", redactor=self._redactor
        )
        self._data: dict[str, object] = {
            "run_id": uuid.uuid4().hex,
            "started_at": _utc_now(),
            "finished_at": None,
            "status": "running",
            "cwd": str(cwd.resolve()),
            "execution_cwd": str((execution_cwd or cwd).resolve()),
            "repository_root": str((repository_root or cwd).resolve()),
            "worktree_path": (
                None if worktree_path is None else str(worktree_path.resolve())
            ),
            "worktree_branch": worktree_branch,
            "worktree_cleanup": worktree_cleanup,
            "command_line_inputs": command_line_inputs,
            "artifact_dir": str(self._artifact_dir),
            "timeline_path": self._relative_path(self._timeline.path),
            "completed_iterations": 0,
            "failure_category": None,
            "failure_message": None,
            "budget_config": None,
            "quality_gate_config": [],
            "issue_source": None,
            "opencode": None,
            "selected_issues": [],
        }
        self._write()

    @classmethod
    def load(cls, path: Path) -> "RunManifest":
        manifest = cls.__new__(cls)
        manifest.path = path.resolve()
        manifest._artifact_dir = manifest.path.parent.resolve()
        manifest._redactor = build_redactor()
        manifest._data = json.loads(manifest.path.read_text(encoding="utf-8"))
        timeline_value = manifest._data.get("timeline_path")
        if not isinstance(timeline_value, str) or not timeline_value:
            timeline_value = "event-timeline.jsonl"
            manifest._data["timeline_path"] = timeline_value
        manifest._timeline = TimelineWriter(
            manifest._resolve_recorded_path(timeline_value)
            or (manifest._artifact_dir / "event-timeline.jsonl"),
            redactor=manifest._redactor,
        )
        return manifest

    def set_redactor(self, redactor: Redactor) -> None:
        self._redactor = redactor
        self._timeline.set_redactor(redactor)

    def _redacted_write_data(self) -> dict[str, object]:
        payload = cast(dict[str, object], self._redactor.redact_object(self._data))
        issue_source_payload = self._data.get("issue_source")
        if issue_source_payload is not None:
            payload["issue_source"] = issue_source_payload
        return payload

    def _write(self) -> None:
        tmp_path = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(self._redacted_write_data(), indent=2) + "\n"
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_path.replace(self.path)
            self._fsync_parent_directory()
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _fsync_parent_directory(self) -> None:
        directory_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _relative_path(self, path: Path) -> str:
        resolved = path.resolve()
        try:
            return str(resolved.relative_to(self._artifact_dir))
        except ValueError:
            return str(resolved)

    def relative_artifact_path(self, path: Path) -> str:
        return self._relative_path(path)

    def _resolve_recorded_path(self, path_value: object) -> Path | None:
        if not isinstance(path_value, str) or not path_value:
            return None
        path = Path(path_value)
        if path.is_absolute():
            return path
        return self._artifact_dir / path

    def _issues(self) -> list[dict[str, object]]:
        return self._data["selected_issues"]  # type: ignore[return-value]

    def _task_entry_from_issue_entry(
        self, issue_entry: dict[str, object]
    ) -> dict[str, object]:
        group_entry = issue_entry.get("issue_group")
        if not isinstance(group_entry, dict):
            group_entry = self._migrate_issue_entry_to_group(issue_entry)
        atomic_tasks = group_entry.get("atomic_tasks")
        if atomic_tasks is None or atomic_tasks == []:
            group_entry = self._restore_empty_issue_group(issue_entry, group_entry)
            atomic_tasks = group_entry.get("atomic_tasks")
        if not isinstance(atomic_tasks, list) or not atomic_tasks:
            raise TypeError("manifest issue group must contain atomic tasks")
        current_atomic_task_id = group_entry.get("current_atomic_task_id")
        for task_entry in atomic_tasks:
            if not isinstance(task_entry, dict):
                continue
            if task_entry.get("atomic_task_id") == current_atomic_task_id:
                return task_entry
        first_task = atomic_tasks[0]
        if not isinstance(first_task, dict):
            raise TypeError("manifest atomic task must be an object")
        return first_task

    def _task_entry(self, issue_index: int) -> dict[str, object]:
        return self._task_entry_from_issue_entry(self._issue_entry(issue_index))

    def _issue_group_entry(self, issue_index: int) -> dict[str, object]:
        issue_entry = self._issue_entry(issue_index)
        group_entry = issue_entry.get("issue_group")
        if not isinstance(group_entry, dict):
            group_entry = self._migrate_issue_entry_to_group(issue_entry)
        return group_entry

    @staticmethod
    def _stage_is_parent_scoped(stage_name: str) -> bool:
        return stage_name == "planning"

    def current_issue_is_atomic_task(self, issue_index: int) -> bool:
        group_entry = self._issue_group_entry(issue_index)
        current_atomic_task_id = group_entry.get("current_atomic_task_id")
        parent_issue_id = group_entry.get("parent_issue_id")
        return (
            isinstance(current_atomic_task_id, str)
            and isinstance(parent_issue_id, str)
            and bool(current_atomic_task_id)
            and bool(parent_issue_id)
            and current_atomic_task_id != parent_issue_id
        )

    def _parent_stage_entries(self, issue_index: int) -> list[dict[str, object]]:
        group_entry = self._issue_group_entry(issue_index)
        parent_stages = group_entry.setdefault("parent_stages", [])
        if not isinstance(parent_stages, list):
            raise TypeError("manifest issue group parent_stages must be a list")
        return parent_stages  # type: ignore[return-value]

    def _stage_entries_for_stage(
        self, issue_index: int, stage_name: str
    ) -> list[dict[str, object]]:
        if self._stage_is_parent_scoped(stage_name):
            return self._parent_stage_entries(issue_index)
        return self._stage_entries(issue_index)

    def _parent_budget_checks(self, issue_index: int) -> list[dict[str, object]]:
        group_entry = self._issue_group_entry(issue_index)
        budget_checks = group_entry.setdefault("parent_budget_checks", [])
        if not isinstance(budget_checks, list):
            raise TypeError("manifest issue group parent_budget_checks must be a list")
        return budget_checks  # type: ignore[return-value]

    def _parent_status_history(self, issue_index: int) -> list[dict[str, object]]:
        group_entry = self._issue_group_entry(issue_index)
        status_history = group_entry.setdefault("parent_status_history", [])
        if not isinstance(status_history, list):
            raise TypeError("manifest issue group parent_status_history must be a list")
        return status_history  # type: ignore[return-value]

    def _group_task_entries(self, issue_index: int) -> list[dict[str, object]]:
        group_entry = self._issue_group_entry(issue_index)
        atomic_tasks = group_entry.get("atomic_tasks")
        if not isinstance(atomic_tasks, list) or not atomic_tasks:
            raise TypeError("manifest issue group must contain atomic tasks")
        task_entries = [task for task in atomic_tasks if isinstance(task, dict)]
        if not task_entries:
            raise TypeError("manifest atomic task must be an object")
        return task_entries

    def _migrate_issue_entry_to_group(
        self, issue_entry: dict[str, object]
    ) -> dict[str, object]:
        issue_id = str(issue_entry.get("issue_id") or "")
        if not issue_id:
            issue_id = issue_identity_key(
                Path(str(issue_entry.get("issue_file") or "legacy-selected-issue")),
                str(issue_entry.get("issue_title") or "legacy selected issue"),
            )
            issue_entry["issue_id"] = issue_id
        task_entry = self._atomic_task_entry_from_issue_entry(issue_entry, issue_id)
        group_entry: dict[str, object] = {
            "group_id": issue_id,
            "parent_issue_id": issue_id,
            "parent_issue_file": issue_entry.get("original_issue_file")
            or issue_entry.get("issue_file"),
            "parent_issue_title": issue_entry.get("issue_title"),
            "parent_provider_type": issue_entry.get("issue_provider_type"),
            "parent_issue_source_ref": issue_entry.get("issue_source_ref"),
            "parent_provider_ref": issue_entry.get("provider_ref"),
            "parent_display_ref": issue_entry.get("display_ref"),
            "parent_provider_name": issue_entry.get("provider_name"),
            "parent_provider_issue_id": issue_entry.get("provider_issue_id"),
            "parent_provider_issue_ref": issue_entry.get("provider_issue_ref"),
            "parent_source_url": issue_entry.get("source_url"),
            "current_atomic_task_id": issue_id,
            "atomic_tasks": [task_entry],
        }
        issue_entry["issue_group"] = group_entry
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        return group_entry

    def _atomic_task_entry_from_issue_entry(
        self, issue_entry: dict[str, object], issue_id: str
    ) -> dict[str, object]:
        task_entry = {
            field_name: issue_entry.get(field_name)
            for field_name in TASK_OWNED_FIELDS
            if field_name in issue_entry
        }
        task_entry.setdefault("issue_file", issue_entry.get("issue_file"))
        task_entry.setdefault("execution_issue_file", issue_entry.get("issue_file"))
        task_entry.setdefault("issue_title", issue_entry.get("issue_title"))
        task_entry.setdefault("current_issue_cycle", 1)
        task_entry.setdefault("max_issue_cycles", 1)
        task_entry.setdefault("remaining_issue_cycles", 0)
        task_entry.setdefault("acceptance_state", [])
        task_entry.setdefault("acceptance_criteria_items", [])
        task_entry.setdefault("source_acceptance_criteria_items", [])
        task_entry.setdefault("commit_artifact_paths", {})
        task_entry.setdefault("commit_changed_files", [])
        task_entry.setdefault("postconditions", [])
        task_entry.setdefault("budget_checks", [])
        task_entry.setdefault("quality_gates", [])
        task_entry.setdefault("stages", [])
        task_entry["atomic_task_id"] = issue_id
        task_entry["order"] = 1
        task_entry["body_workfile_path"] = (
            issue_entry.get("workfile_path") or issue_entry.get("issue_file")
        )
        task_entry["commit_metadata"] = {
            "commit_hash": task_entry.get("commit_hash"),
            "commit_branch": task_entry.get("commit_branch"),
            "commit_changed_files": task_entry.get("commit_changed_files", []),
            "commit_message": task_entry.get("commit_message"),
            "commit_artifact_paths": task_entry.get("commit_artifact_paths", {}),
        }
        return task_entry

    def _restore_empty_issue_group(
        self, issue_entry: dict[str, object], group_entry: dict[str, object]
    ) -> dict[str, object]:
        issue_id = str(
            group_entry.get("parent_issue_id") or issue_entry.get("issue_id") or ""
        )
        if not issue_id:
            issue_id = issue_identity_key(
                Path(str(issue_entry.get("issue_file") or "legacy-selected-issue")),
                str(issue_entry.get("issue_title") or "legacy selected issue"),
            )
            issue_entry["issue_id"] = issue_id
        if not issue_entry.get("issue_id"):
            issue_entry["issue_id"] = issue_id
        task_entry = self._atomic_task_entry_from_issue_entry(issue_entry, issue_id)
        if not group_entry.get("group_id"):
            group_entry["group_id"] = issue_id
        if not group_entry.get("parent_issue_id"):
            group_entry["parent_issue_id"] = issue_id
        if group_entry.get("parent_issue_file") is None:
            group_entry["parent_issue_file"] = (
                issue_entry.get("original_issue_file") or issue_entry.get("issue_file")
            )
        if group_entry.get("parent_issue_title") is None:
            group_entry["parent_issue_title"] = issue_entry.get("issue_title")
        group_entry["current_atomic_task_id"] = issue_id
        group_entry["atomic_tasks"] = [task_entry]
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        return group_entry

    def _sync_issue_entry_from_task(
        self,
        issue_entry: dict[str, object],
        task_entry: dict[str, object] | None = None,
    ) -> None:
        if task_entry is None:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
        for field_name in TASK_OWNED_FIELDS:
            if field_name in task_entry:
                issue_entry[field_name] = task_entry[field_name]

    def issue_group_model(self, issue_index: int) -> IssueGroupManifest:
        issue_entry = self._issue_entry(issue_index)
        group_entry = issue_entry.get("issue_group")
        if not isinstance(group_entry, dict):
            group_entry = self._migrate_issue_entry_to_group(issue_entry)
        atomic_tasks = group_entry.get("atomic_tasks")
        if atomic_tasks is None or atomic_tasks == []:
            group_entry = self._restore_empty_issue_group(issue_entry, group_entry)
            atomic_tasks = group_entry.get("atomic_tasks")
        if not isinstance(atomic_tasks, list):
            raise TypeError("manifest issue group atomic_tasks must be a list")
        task_models: list[AtomicIssueManifest] = []
        for task_entry in atomic_tasks:
            if not isinstance(task_entry, dict):
                raise TypeError("manifest atomic task must be an object")
            task_models.append(
                AtomicIssueManifest(
                    atomic_task_id=str(task_entry["atomic_task_id"]),
                    order=int(task_entry["order"]),
                    title=str(task_entry.get("issue_title") or ""),
                    issue_file=Path(str(task_entry.get("issue_file") or "")),
                    body_workfile_path=(
                        Path(str(task_entry["body_workfile_path"]))
                        if task_entry.get("body_workfile_path")
                        else None
                    ),
                    acceptance_state=tuple(
                        cast(
                            list[dict[str, object]],
                            task_entry.get("acceptance_state", []),
                        )
                    ),
                    current_cycle=int(task_entry.get("current_issue_cycle", 1)),
                    max_cycles=int(task_entry.get("max_issue_cycles", 1)),
                    pipeline_cursor=cast(
                        dict[str, object] | None, task_entry.get("pipeline_cursor")
                    ),
                    stage_records=tuple(
                        cast(list[dict[str, object]], task_entry.get("stages", []))
                    ),
                    commit_metadata=cast(
                        dict[str, object | None], task_entry.get("commit_metadata", {})
                    ),
                )
            )
        return IssueGroupManifest(
            group_id=str(group_entry["group_id"]),
            parent_issue_id=str(group_entry["parent_issue_id"]),
            parent_issue_file=Path(str(group_entry.get("parent_issue_file") or "")),
            parent_issue_title=str(group_entry.get("parent_issue_title") or ""),
            provider_type=str(group_entry.get("parent_provider_type") or "local"),
            provider_issue_id=(
                str(group_entry["parent_provider_issue_id"])
                if group_entry.get("parent_provider_issue_id") is not None
                else None
            ),
            current_atomic_task_id=str(group_entry["current_atomic_task_id"]),
            atomic_tasks=tuple(task_models),
        )

    def replace_issue_group_atomic_tasks(
        self, issue_index: int, atomic_tasks: list[dict[str, object]]
    ) -> None:
        if not atomic_tasks:
            raise ValueError("issue group must contain at least one atomic task")

        def task_order(task: dict[str, object]) -> int:
            value = task.get("order")
            if value is None:
                return 0
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, (int, float, str)):
                return int(value)
            return 0

        issue_entry = self._issue_entry(issue_index)
        group_entry = issue_entry.get("issue_group")
        if not isinstance(group_entry, dict):
            group_entry = self._migrate_issue_entry_to_group(issue_entry)
        ordered_tasks = sorted(
            atomic_tasks,
            key=task_order,
        )
        group_entry["atomic_tasks"] = ordered_tasks
        current_id = group_entry.get("current_atomic_task_id")
        if not any(task.get("atomic_task_id") == current_id for task in ordered_tasks):
            group_entry["current_atomic_task_id"] = (
                ordered_tasks[0].get("atomic_task_id") if ordered_tasks else None
            )
        if ordered_tasks:
            current_task = next(
                (
                    task
                    for task in ordered_tasks
                    if task.get("atomic_task_id")
                    == group_entry.get("current_atomic_task_id")
                ),
                ordered_tasks[0],
            )
            self._sync_issue_entry_from_task(issue_entry, current_task)
        self._write()

    def current_atomic_task_id(self, issue_index: int) -> str:
        group_entry = self._issue_group_entry(issue_index)
        current_atomic_task_id = group_entry.get("current_atomic_task_id")
        if not isinstance(current_atomic_task_id, str) or not current_atomic_task_id:
            raise TypeError("manifest selected issue is missing current atomic task")
        return current_atomic_task_id

    def has_next_atomic_task(self, issue_index: int) -> bool:
        current_task_id = self.current_atomic_task_id(issue_index)
        seen_current = False
        for task_entry in self._group_task_entries(issue_index):
            if seen_current:
                return True
            if task_entry.get("atomic_task_id") == current_task_id:
                seen_current = True
        return False

    def advance_to_next_atomic_task(
        self,
        issue_index: int,
        *,
        selected_branch: str,
        selected_commit: str,
        base_branch: str,
        base_commit: str,
        base_worktree_status: tuple[str, ...],
    ) -> str:
        issue_entry = self._issue_entry(issue_index)
        group_entry = self._issue_group_entry(issue_index)
        current_task_id = self.current_atomic_task_id(issue_index)
        task_entries = self._group_task_entries(issue_index)
        current_index = next(
            (
                index
                for index, task_entry in enumerate(task_entries)
                if task_entry.get("atomic_task_id") == current_task_id
            ),
            None,
        )
        if current_index is None:
            raise TypeError("manifest selected issue is missing current atomic task")
        next_index = current_index + 1
        if next_index >= len(task_entries):
            raise IndexError("manifest selected issue has no later atomic task")
        next_task = task_entries[next_index]
        next_task_id = next_task.get("atomic_task_id")
        if not isinstance(next_task_id, str) or not next_task_id:
            raise TypeError("manifest selected issue is missing next atomic task")
        next_task["selected_branch"] = selected_branch
        next_task["selected_commit"] = selected_commit
        next_task["base_branch"] = base_branch
        next_task["base_commit"] = base_commit
        next_task["base_worktree_status"] = list(base_worktree_status)
        next_task["initial_state"] = "selected"
        next_task["current_state"] = "selected"
        next_task["final_state"] = None
        next_task["failure_category"] = None
        next_task["failure_message"] = None
        next_task["post_review_action"] = None
        next_task["post_review_target_cycle"] = None
        status_history = next_task.get("status_history")
        if not isinstance(status_history, list) or not status_history:
            next_task["status_history"] = [
                {
                    "state": "selected",
                    "machine_status": issue_machine_status("selected"),
                    "recorded_at": _utc_now(),
                }
            ]
        group_entry["current_atomic_task_id"] = next_task_id
        next_task["pipeline_cursor"] = {
            "issue_id": issue_entry["issue_id"],
            "group_id": group_entry["group_id"],
            "atomic_task_id": next_task_id,
            "issue_file": next_task.get("issue_file"),
            "cycle_number": self.issue_current_cycle(issue_index),
            "stage_name": "selection",
            "status": "selected",
            "attempt_number": 0,
        }
        self._sync_issue_entry_from_task(issue_entry, next_task)
        self._write()
        return str(next_task.get("issue_title") or next_task_id)

    def _issue_context(
        self, issue_index: int | None, stage_name: str | None = None
    ) -> tuple[int | None, str | None]:
        if issue_index is None:
            return None, None
        issue_entry = self._issue_entry(issue_index)
        if self._stage_is_parent_scoped(stage_name or ""):
            group_entry = self._issue_group_entry(issue_index)
            issue_title = group_entry.get("parent_issue_title") or issue_entry.get(
                "issue_title"
            )
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            issue_title = task_entry.get("issue_title") or issue_entry.get(
                "issue_title"
            )
        iteration_number = issue_entry.get("iteration_number")
        return (
            iteration_number if isinstance(iteration_number, int) else None,
            issue_title if isinstance(issue_title, str) else None,
        )

    @property
    def data(self) -> dict[str, object]:
        return self._data

    @property
    def artifact_dir(self) -> Path:
        return self._artifact_dir

    @property
    def timeline_path(self) -> Path:
        return self._timeline.path

    @property
    def cwd(self) -> Path:
        return Path(str(self._data["cwd"]))

    @property
    def repository_root(self) -> Path:
        repository_root = self._data.get("repository_root")
        if isinstance(repository_root, str) and repository_root:
            return Path(repository_root)
        return self.cwd

    @property
    def execution_cwd(self) -> Path:
        execution_cwd = self._data.get("execution_cwd")
        if isinstance(execution_cwd, str) and execution_cwd:
            return Path(execution_cwd)
        return self.cwd

    @property
    def command_line_inputs(self) -> list[str]:
        value = self._data.get("command_line_inputs", [])
        if not isinstance(value, list):
            return []
        return [str(item) for item in value]

    @property
    def completed_iterations(self) -> int:
        completed = self._data.get("completed_iterations", 0)
        if isinstance(completed, bool):
            return int(completed)
        if isinstance(completed, (int, float, str)):
            return int(completed)
        return 0

    @property
    def selected_issues(self) -> list[dict[str, object]]:
        return self._issues()

    @property
    def issue_source_payload(self) -> object | None:
        return self._data.get("issue_source")

    @property
    def opencode_payload(self) -> object | None:
        return self._data.get("opencode")

    @property
    def pull_request_provider_payload(self) -> object | None:
        return self._data.get("pull_request_provider")

    @property
    def run_id(self) -> str:
        value = self._data.get("run_id")
        if isinstance(value, str):
            return value
        raise TypeError("manifest run_id must be a string")

    def _issue_entry(self, issue_index: int) -> dict[str, object]:
        return self._issues()[issue_index]

    def pipeline_cursor(self, issue_index: int) -> PersistedPipelineCursor | None:
        task_payload = self._task_entry(issue_index).get("pipeline_cursor")
        group_entry = self._issue_group_entry(issue_index)
        parent_payload = group_entry.get("parent_pipeline_cursor")
        payload = task_payload
        parent_planning_cursor = (
            isinstance(parent_payload, dict)
            and parent_payload.get("stage_name") == "planning"
        )
        if parent_planning_cursor and (
            not isinstance(payload, dict)
            or (
                payload.get("stage_name") == "selection"
                and not self.current_issue_is_atomic_task(issue_index)
            )
        ):
            payload = parent_payload
        if not isinstance(payload, dict):
            return None
        issue_id = payload.get("issue_id")
        group_id = payload.get("group_id")
        atomic_task_id = payload.get("atomic_task_id")
        cycle_number = payload.get("cycle_number")
        stage_name = payload.get("stage_name")
        status = payload.get("status")
        attempt_number = payload.get("attempt_number")
        issue_file = payload.get("issue_file")
        if (
            not isinstance(issue_id, str)
            or not isinstance(group_id, str)
            or not isinstance(atomic_task_id, str)
            or not isinstance(cycle_number, int)
            or not isinstance(stage_name, str)
            or not isinstance(status, str)
            or not isinstance(attempt_number, int)
        ):
            return None
        return PersistedPipelineCursor(
            issue_id=issue_id,
            group_id=group_id,
            atomic_task_id=atomic_task_id,
            issue_file=(
                issue_file if isinstance(issue_file, str) and issue_file else None
            ),
            cycle_number=cycle_number,
            stage_name=stage_name,
            status=status,
            attempt_number=attempt_number,
        )

    def record_pipeline_cursor(
        self,
        issue_index: int,
        *,
        stage_name: str,
        status: str,
        attempt_number: int,
        cycle_number: int,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        issue_group = issue_entry.get("issue_group")
        if not isinstance(issue_group, dict):
            raise TypeError("manifest selected issue is missing issue group metadata")
        issue_id = issue_entry.get("issue_id")
        group_id = issue_group.get("group_id")
        parent_scoped = self._stage_is_parent_scoped(stage_name)
        if parent_scoped:
            atomic_task_id = issue_group.get("parent_issue_id") or issue_id
            issue_file = issue_group.get("parent_issue_file") or issue_entry.get(
                "issue_file"
            )
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            atomic_task_id = task_entry.get("atomic_task_id")
            issue_file = task_entry.get("issue_file")
        if not isinstance(issue_id, str) or not issue_id:
            raise TypeError(
                "manifest selected issue is missing issue identity metadata"
            )
        if not isinstance(group_id, str) or not group_id:
            raise TypeError(
                "manifest selected issue is missing group identity metadata"
            )
        if not isinstance(atomic_task_id, str) or not atomic_task_id:
            raise TypeError("manifest selected issue is missing task identity metadata")
        cursor_payload = {
            "issue_id": issue_id,
            "group_id": group_id,
            "atomic_task_id": atomic_task_id,
            "issue_file": (
                issue_file if isinstance(issue_file, str) and issue_file else None
            ),
            "cycle_number": cycle_number,
            "stage_name": stage_name,
            "status": status,
            "attempt_number": attempt_number,
        }
        if parent_scoped:
            issue_group["parent_pipeline_cursor"] = cursor_payload
        else:
            task_entry["pipeline_cursor"] = cursor_payload
            self._sync_issue_entry_from_task(issue_entry, task_entry)
        self._write()

    def _stage_entries(self, issue_index: int) -> list[dict[str, object]]:
        return self._task_entry(issue_index)["stages"]  # type: ignore[return-value]

    def quality_gate_results(self, issue_index: int) -> list[dict[str, object]]:
        task_entry = self._task_entry(issue_index)
        quality_gates = task_entry.setdefault("quality_gates", [])
        if not isinstance(quality_gates, list):
            raise TypeError("manifest issue quality_gates must be a list")
        return quality_gates

    def _stage_entry(self, issue_index: int, stage_name: str) -> dict[str, object]:
        stage_entries = self._stage_entries_for_stage(issue_index, stage_name)
        for stage_entry in reversed(stage_entries):
            if stage_entry["stage_name"] == stage_name:
                return stage_entry
        raise KeyError(stage_name)

    def latest_stage_entry_for_cycle(
        self, issue_index: int, stage_name: str, cycle_number: int
    ) -> dict[str, object] | None:
        stage_entries = self._stage_entries_for_stage(issue_index, stage_name)
        for stage_entry in reversed(stage_entries):
            if (
                stage_entry["stage_name"] == stage_name
                and stage_entry.get("cycle_number") == cycle_number
            ):
                return stage_entry
        return None

    def _stage_artifacts(self, stage_entry: dict[str, object]) -> dict[str, object]:
        artifacts = stage_entry.setdefault("artifacts", {})
        if not isinstance(artifacts, dict):
            raise TypeError("manifest stage artifacts must be an object")
        return artifacts

    def _record_stage_artifact(
        self,
        *,
        stage_entry: dict[str, object],
        artifact_name: str,
        artifact_path: Path,
    ) -> None:
        self._stage_artifacts(stage_entry)[artifact_name] = self._relative_path(
            artifact_path
        )

    def _record_stage_artifact_if_changed(
        self,
        *,
        issue_index: int,
        stage_name: str,
        stage_entry: dict[str, object],
        artifact_name: str,
        artifact_type: str,
        artifact_path: Path,
    ) -> None:
        relative_path = self._relative_path(artifact_path)
        artifacts = self._stage_artifacts(stage_entry)
        if artifacts.get(artifact_name) == relative_path:
            return
        artifacts[artifact_name] = relative_path
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name=stage_name,
            artifact_type=artifact_type,
            path=artifact_path,
        )

    def _write_model_stage_usage_summary(
        self,
        *,
        issue_index: int,
        stage_name: str,
        stage_entry: dict[str, object],
    ) -> None:
        if stage_entry.get("stage_kind") != "model":
            return
        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        if attempt_dir is None:
            return
        artifacts = stage_entry.get("artifacts")
        if not isinstance(artifacts, dict):
            return
        prompt_path = self._resolve_recorded_path(artifacts.get("prompt"))
        output_path = self._resolve_recorded_path(artifacts.get("output"))
        _, json_path, markdown_path = write_stage_usage_summary(
            store=StageArtifactStore(attempt_dir),
            stage_name=stage_name,
            prompt_path=prompt_path,
            output_path=output_path,
        )
        self._record_stage_artifact_if_changed(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
            artifact_name="usage_summary_json",
            artifact_type="usage_summary_json",
            artifact_path=json_path,
        )
        self._record_stage_artifact_if_changed(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
            artifact_name="usage_summary_md",
            artifact_type="usage_summary_md",
            artifact_path=markdown_path,
        )

    def _write_model_stage_recovery_summary(
        self,
        *,
        issue_index: int,
        stage_name: str,
        stage_entry: dict[str, object],
    ) -> None:
        if stage_entry.get("stage_kind") != "model":
            return
        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        if attempt_dir is None:
            return
        artifacts = stage_entry.get("artifacts")
        if not isinstance(artifacts, dict):
            return
        usage_summary_path = self._resolve_recorded_path(
            artifacts.get("usage_summary_json")
        )
        output_path = self._resolve_recorded_path(artifacts.get("output"))
        cycle_number = stage_entry.get("cycle_number")
        related_quality_gate_results = tuple(
            result
            for result in self.quality_gate_results(issue_index)
            if result.get("cycle_number") == cycle_number
        )
        summary = build_stage_recovery_summary(
            stage_name=stage_name,
            stage_entry=stage_entry,
            usage_summary_path=usage_summary_path,
            output_path=output_path,
            related_quality_gate_results=related_quality_gate_results,
        )
        json_path, markdown_path = write_stage_recovery_summary(
            store=StageArtifactStore(attempt_dir),
            summary=summary,
        )
        self._record_stage_artifact_if_changed(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
            artifact_name="recovery_summary_json",
            artifact_type="recovery_summary_json",
            artifact_path=json_path,
        )
        self._record_stage_artifact_if_changed(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
            artifact_name="recovery_summary_md",
            artifact_type="recovery_summary_md",
            artifact_path=markdown_path,
        )

    def _refresh_cycle_model_recovery_summaries(
        self, issue_index: int, cycle_number: int
    ) -> None:
        for stage_entry in self._stage_entries(issue_index):
            if (
                stage_entry.get("stage_kind") == "model"
                and stage_entry.get("cycle_number") == cycle_number
            ):
                stage_name = stage_entry.get("stage_name")
                if isinstance(stage_name, str):
                    self._write_model_stage_recovery_summary(
                        issue_index=issue_index,
                        stage_name=stage_name,
                        stage_entry=stage_entry,
                    )

    def stage_artifact_path(
        self, issue_index: int, stage_name: str, artifact_name: str
    ) -> Path | None:
        try:
            stage_entry = self._stage_entry(issue_index, stage_name)
        except KeyError:
            return None
        artifacts = stage_entry.get("artifacts")
        if not isinstance(artifacts, dict):
            return None
        return self._resolve_recorded_path(artifacts.get(artifact_name))

    def stage_attempt_count(self, issue_index: int, stage_name: str) -> int:
        return sum(
            1
            for stage_entry in self._stage_entries_for_stage(issue_index, stage_name)
            if stage_entry["stage_name"] == stage_name
        )

    def record_issue_selection(
        self,
        *,
        issue_file: Path,
        original_issue_file: Path | None = None,
        issue_provider_type: str = "local",
        issue_source_ref: str | None = None,
        issue_title: str,
        issue_ref: IssueProviderRef | None = None,
        source_url: str | None = None,
        issue_heading: str | None = None,
        provider_name: str | None = None,
        provider_issue_id: str | None = None,
        provider_issue_ref: str | None = None,
        source_label: str | None = None,
        workfile_path: Path | None = None,
        iteration_number: int,
        initial_state: str,
        selected_branch: str,
        selected_commit: str,
        git_safety_enforced: bool = True,
        base_branch: str | None = None,
        base_commit: str | None = None,
        base_worktree_status: tuple[str, ...] = (),
        max_issue_cycles: int = 1,
        issue_lock: IssueLockLease | None = None,
        worktree_branch: str | None = None,
        worktree_path: Path | None = None,
        acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...] = (),
        acceptance_records: tuple[AcceptanceCriterionRecord, ...] = (),
        acceptance_issue_status: str | None = None,
    ) -> int:
        issues = self._issues()
        if not acceptance_records and acceptance_criteria_items:
            acceptance_records = bootstrap_acceptance_criteria_records(
                acceptance_criteria_items,
                origin=acceptance_origin_for_provider_type(issue_provider_type),
                issue_status=acceptance_issue_status,
            )
        issue_id = issue_identity_key(
            issue_file,
            issue_title,
            original_issue_file=original_issue_file,
            issue_ref=issue_ref,
        )
        status_history = [
            {
                "state": initial_state,
                "machine_status": issue_machine_status(initial_state),
                "recorded_at": _utc_now(),
            }
        ]
        issue_entry: dict[str, object] = {
            "issue_id": issue_id,
            "issue_file": self._relative_path(issue_file),
            "original_issue_file": (
                None
                if original_issue_file is None
                else self._relative_path(original_issue_file)
            ),
            "issue_provider_type": issue_provider_type,
            "issue_source_ref": issue_source_ref,
            "execution_issue_file": self._relative_path(issue_file),
            "issue_title": issue_title,
            "iteration_number": iteration_number,
            "initial_state": initial_state,
            "current_state": initial_state,
            "final_state": None,
            "status_history": status_history,
            "issue_lock": (
                None
                if issue_lock is None
                else {
                    "path": self._relative_path(issue_lock.lock_path),
                    "issue_id": issue_lock.record.issue_id,
                    "run_id": issue_lock.record.run_id,
                }
            ),
            "selected_branch": selected_branch,
            "selected_commit": selected_commit,
            "git_safety_enforced": git_safety_enforced,
            "base_branch": base_branch,
            "base_commit": base_commit,
            "base_worktree_status": list(base_worktree_status),
            "implementation_changed_files": [],
            "current_issue_cycle": 1,
            "max_issue_cycles": max_issue_cycles,
            "remaining_issue_cycles": max_issue_cycles - 1,
            "pipeline_cursor": {
                "issue_id": issue_id,
                "group_id": issue_id,
                "atomic_task_id": issue_id,
                "issue_file": self._relative_path(issue_file),
                "cycle_number": 1,
                "stage_name": "selection",
                "status": "selected",
                "attempt_number": 0,
            },
            "post_review_action": None,
            "post_review_target_cycle": None,
            "worktree_branch": worktree_branch,
            "worktree_path": (
                None if worktree_path is None else self._relative_path(worktree_path)
            ),
            "acceptance_state": serialize_acceptance_records(acceptance_records),
            "acceptance_criteria_items": serialize_acceptance_criteria_items(
                active_acceptance_criteria_items(acceptance_records)
                if acceptance_records
                else acceptance_criteria_items
            ),
            "source_acceptance_criteria_items": serialize_acceptance_criteria_items(
                acceptance_criteria_items
            ),
            "acceptance_issue_status": acceptance_issue_status,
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
            "postconditions": [],
            "failure_category": None,
            "failure_message": None,
            "budget_checks": [],
            "quality_gates": [],
            "stages": [],
        }
        atomic_task_entry = {
            field_name: issue_entry[field_name]
            for field_name in TASK_OWNED_FIELDS
            if field_name in issue_entry
        }
        atomic_task_entry["atomic_task_id"] = issue_id
        atomic_task_entry["order"] = 1
        atomic_task_entry["body_workfile_path"] = (
            self._relative_path(workfile_path)
            if workfile_path is not None
            else self._relative_path(issue_file)
        )
        atomic_task_entry["commit_metadata"] = {
            "commit_hash": None,
            "commit_branch": None,
            "commit_changed_files": [],
            "commit_message": None,
            "commit_artifact_paths": {},
        }
        issue_entry["issue_group"] = {
            "group_id": issue_id,
            "parent_issue_id": issue_id,
            "parent_issue_file": (
                self._relative_path(original_issue_file)
                if original_issue_file is not None
                else self._relative_path(issue_file)
            ),
            "parent_issue_title": issue_title,
            "parent_provider_type": issue_provider_type,
            "parent_issue_source_ref": issue_source_ref,
            "parent_provider_ref": None,
            "parent_display_ref": None,
            "parent_provider_name": provider_name,
            "parent_provider_issue_id": provider_issue_id,
            "parent_provider_issue_ref": provider_issue_ref,
            "parent_source_url": source_url,
            "parent_current_state": initial_state,
            "parent_final_state": None,
            "parent_status_history": list(status_history),
            "parent_pipeline_cursor": {
                "issue_id": issue_id,
                "group_id": issue_id,
                "atomic_task_id": issue_id,
                "issue_file": self._relative_path(issue_file),
                "cycle_number": 1,
                "stage_name": "selection",
                "status": "selected",
                "attempt_number": 0,
            },
            "parent_budget_checks": [],
            "parent_stages": [],
            "current_atomic_task_id": issue_id,
            "atomic_tasks": [atomic_task_entry],
        }
        if issue_ref is not None:
            issue_entry["provider_ref"] = issue_provider_ref_to_dict(issue_ref)
            issue_entry["display_ref"] = issue_ref.display_ref
            issue_group = cast(dict[str, object], issue_entry["issue_group"])
            issue_group["parent_provider_ref"] = issue_entry["provider_ref"]
            issue_group["parent_display_ref"] = issue_ref.display_ref
        if source_url is not None:
            issue_entry["source_url"] = source_url
        if issue_lock is not None:
            issue_lock_entry = issue_entry["issue_lock"]
            if isinstance(issue_lock_entry, dict):
                if issue_lock.record.provider_ref is not None:
                    issue_lock_entry["provider_ref"] = issue_provider_ref_to_dict(
                        issue_lock.record.provider_ref
                    )
                    issue_lock_entry["display_ref"] = issue_lock.record.display_ref
                if issue_lock.record.source_url is not None:
                    issue_lock_entry["source_url"] = issue_lock.record.source_url
        if issue_heading is not None:
            issue_entry["issue_heading"] = issue_heading
        if provider_name is not None:
            issue_entry["provider_name"] = provider_name
        if provider_issue_id is not None:
            issue_entry["provider_issue_id"] = provider_issue_id
        if provider_issue_ref is not None:
            issue_entry["provider_issue_ref"] = provider_issue_ref
        if source_label is not None:
            issue_entry["source_label"] = source_label
        if workfile_path is not None:
            issue_entry["workfile_path"] = self._relative_path(workfile_path)
            atomic_task_entry["workfile_path"] = self._relative_path(workfile_path)
        issues.append(issue_entry)
        event_payload: dict[str, object] = {
            "issue_id": issue_id,
            "issue_file": self._relative_path(issue_file),
            "original_issue_file": (
                None
                if original_issue_file is None
                else self._relative_path(original_issue_file)
            ),
            "issue_provider_type": issue_provider_type,
            "issue_source_ref": issue_source_ref,
            "execution_issue_file": self._relative_path(issue_file),
            "selected_branch": selected_branch,
            "selected_commit": selected_commit,
            "git_safety_enforced": git_safety_enforced,
            "base_branch": base_branch,
            "base_commit": base_commit,
            "base_worktree_status": list(base_worktree_status),
            "issue_lock_path": (
                None
                if issue_lock is None
                else self._relative_path(issue_lock.lock_path)
            ),
            "worktree_branch": worktree_branch,
            "worktree_path": (
                None if worktree_path is None else self._relative_path(worktree_path)
            ),
        }
        if issue_ref is not None:
            event_payload["provider_ref"] = issue_provider_ref_to_dict(issue_ref)
            event_payload["display_ref"] = issue_ref.display_ref
        if source_url is not None:
            event_payload["source_url"] = source_url
        if provider_name is not None:
            event_payload["provider_name"] = provider_name
        if provider_issue_id is not None:
            event_payload["provider_issue_id"] = provider_issue_id
        if provider_issue_ref is not None:
            event_payload["provider_issue_ref"] = provider_issue_ref
        if source_label is not None:
            event_payload["source_label"] = source_label
        if workfile_path is not None:
            event_payload["workfile_path"] = self._relative_path(workfile_path)
        self.emit_timeline_event(
            event_type="issue_selected",
            payload=event_payload,
            issue_index=len(issues) - 1,
        )
        self._write()
        return len(issues) - 1

    def record_implementation_changed_files(
        self,
        issue_index: int,
        *,
        changed_files: tuple[str, ...],
        base_commit: str,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["implementation_changed_files"] = list(changed_files)
        task_entry["implementation_changed_files_base_commit"] = base_commit
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="implementation_changed_files",
            payload={
                "base_commit": base_commit,
                "changed_files": list(changed_files),
            },
            issue_index=issue_index,
            stage_name="implementation",
        )
        self._write()

    def issue_base_commit(self, issue_index: int) -> str | None:
        value = self._task_entry(issue_index).get("base_commit")
        return value if isinstance(value, str) and value else None

    def issue_git_safety_enforced(self, issue_index: int) -> bool:
        return self._issue_entry(issue_index).get("git_safety_enforced") is not False

    def issue_implementation_changed_files(self, issue_index: int) -> tuple[str, ...]:
        value = self._task_entry(issue_index).get("implementation_changed_files")
        if not isinstance(value, list):
            return ()
        return tuple(str(item) for item in value if str(item))

    def record_issue_acceptance_criteria(
        self,
        issue_index: int,
        *,
        acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
        acceptance_issue_status: str | None = None,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        previous_source_items = acceptance_criteria_items_from_mapping_list(
            task_entry.get("source_acceptance_criteria_items")
        )
        acceptance_records = reconcile_acceptance_criteria_records(
            self.issue_acceptance_records(issue_index),
            acceptance_criteria_items,
            issue_status=acceptance_issue_status,
            previous_source_items=previous_source_items,
        )
        task_entry["acceptance_state"] = serialize_acceptance_records(
            acceptance_records
        )
        task_entry["acceptance_criteria_items"] = serialize_acceptance_criteria_items(
            active_acceptance_criteria_items(acceptance_records)
        )
        task_entry["source_acceptance_criteria_items"] = (
            serialize_acceptance_criteria_items(acceptance_criteria_items)
        )
        task_entry["acceptance_issue_status"] = acceptance_issue_status
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self._write()

    def issue_acceptance_records(
        self, issue_index: int
    ) -> tuple[AcceptanceCriterionRecord, ...]:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        issue_provider_type = issue_entry.get("issue_provider_type")
        acceptance_issue_status = task_entry.get("acceptance_issue_status")
        return manifest_acceptance_criteria_records(
            task_entry.get("acceptance_state"),
            compatibility_items=task_entry.get("acceptance_criteria_items"),
            issue_provider_type=(
                issue_provider_type if isinstance(issue_provider_type, str) else None
            ),
            issue_status=(
                acceptance_issue_status
                if isinstance(acceptance_issue_status, str)
                else None
            ),
        )

    def replace_issue_acceptance_records(
        self,
        issue_index: int,
        acceptance_records: tuple[AcceptanceCriterionRecord, ...],
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["acceptance_state"] = serialize_acceptance_records(
            acceptance_records
        )
        task_entry["acceptance_criteria_items"] = serialize_acceptance_criteria_items(
            active_acceptance_criteria_items(acceptance_records)
        )
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self._write()

    def emit_timeline_event(
        self,
        *,
        event_type: str,
        payload: dict[str, object],
        issue_index: int | None = None,
        stage_name: str | None = None,
    ) -> None:
        iteration_number, issue_title = self._issue_context(issue_index, stage_name)
        self._timeline.write_event(
            run_id=self.run_id,
            event_type=event_type,
            payload=payload,
            iteration_number=iteration_number,
            issue_title=issue_title,
            stage_name=stage_name,
        )

    def _emit_artifact_event(
        self,
        *,
        issue_index: int,
        stage_name: str,
        artifact_type: str,
        path: Path,
    ) -> None:
        self.emit_timeline_event(
            event_type="artifact",
            payload={
                "artifact_type": artifact_type,
                "path": self._relative_path(path),
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )

    def record_budget_config(self, *, budgets: dict[str, int | float | None]) -> None:
        self._data["budget_config"] = budgets
        self._write()

    def record_quality_gate_config(self, *, commands: tuple[str, ...]) -> None:
        self._data["quality_gate_config"] = list(commands)
        self._write()

    def record_issue_source_config(self, issue_source: IssueSourceConfig) -> None:
        self._data["issue_source"] = serialize_issue_source_config(issue_source)
        self._write()

    def record_pull_request_provider_config(
        self,
        pull_request_provider: PullRequestProviderConfig | None,
    ) -> None:
        self._data["pull_request_provider"] = serialize_pull_request_provider_config(
            pull_request_provider
        )
        self._write()

    def record_opencode_config(self, opencode: OpenCodeConfig) -> None:
        self._data["opencode"] = serialize_opencode_config(opencode)
        self._write()

    def record_execution_context(
        self,
        *,
        execution_cwd: Path,
        worktree_path: Path | None,
        worktree_branch: str | None,
        worktree_cleanup: bool,
    ) -> None:
        self._data["execution_cwd"] = str(execution_cwd.resolve())
        self._data["worktree_path"] = (
            None if worktree_path is None else str(worktree_path.resolve())
        )
        self._data["worktree_branch"] = worktree_branch
        self._data["worktree_cleanup"] = worktree_cleanup
        self.emit_timeline_event(
            event_type="execution_context",
            payload={
                "execution_cwd": str(execution_cwd.resolve()),
                "worktree_path": (
                    None if worktree_path is None else str(worktree_path.resolve())
                ),
                "worktree_branch": worktree_branch,
                "worktree_cleanup": worktree_cleanup,
            },
        )
        self._write()

    def record_issue_state(
        self, issue_index: int, state: str, *, stage_name: str | None = None
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        parent_scoped = stage_name == "planning" or state.startswith("planning_")
        if parent_scoped:
            group_entry = self._issue_group_entry(issue_index)
            group_entry["parent_current_state"] = state
            status_history = self._parent_status_history(issue_index)
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            task_entry["current_state"] = state
            status_history_value = task_entry.setdefault("status_history", [])
            if not isinstance(status_history_value, list):
                raise TypeError("manifest issue status_history must be a list")
            status_history = cast(list[dict[str, object]], status_history_value)
        status_history.append(
            {
                "state": state,
                "machine_status": issue_machine_status(state),
                "recorded_at": _utc_now(),
            }
        )
        final_state = state if state in {
            "review_skipped",
            "review_done",
            "commit_done",
            "failed",
            "interrupted",
        } else None
        if parent_scoped:
            group_entry["parent_final_state"] = final_state
            issue_entry["current_state"] = state
            issue_entry["final_state"] = final_state
            issue_entry["status_history"] = list(status_history)
        else:
            task_entry["final_state"] = final_state
            self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="issue_state",
            payload={"state": state},
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self._write()

    def issue_current_cycle(self, issue_index: int) -> int:
        value = self._task_entry(issue_index).get("current_issue_cycle", 1)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return 1

    def issue_max_cycles(self, issue_index: int) -> int:
        value = self._task_entry(issue_index).get("max_issue_cycles", 1)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return 1

    def issue_remaining_cycles(self, issue_index: int) -> int:
        value = self._task_entry(issue_index).get("remaining_issue_cycles")
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return max(
            self.issue_max_cycles(issue_index) - self.issue_current_cycle(issue_index),
            0,
        )

    def advance_issue_cycle(self, issue_index: int) -> int:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        next_cycle = self.issue_current_cycle(issue_index) + 1
        max_cycles = self.issue_max_cycles(issue_index)
        task_entry["current_issue_cycle"] = next_cycle
        task_entry["remaining_issue_cycles"] = max(max_cycles - next_cycle, 0)
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="issue_cycle",
            payload={
                "current_issue_cycle": next_cycle,
                "max_issue_cycles": max_cycles,
                "remaining_issue_cycles": max(max_cycles - next_cycle, 0),
            },
            issue_index=issue_index,
        )
        self._write()
        return next_cycle

    def issue_post_review_action(self, issue_index: int) -> str | None:
        value = self._task_entry(issue_index).get("post_review_action")
        return value if isinstance(value, str) and value else None

    def issue_post_review_target_cycle(self, issue_index: int) -> int | None:
        value = self._task_entry(issue_index).get("post_review_target_cycle")
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return None

    def record_post_review_action(
        self,
        issue_index: int,
        *,
        action: str,
        target_cycle: int | None = None,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["post_review_action"] = action
        task_entry["post_review_target_cycle"] = target_cycle
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        payload: dict[str, object] = {"action": action}
        if target_cycle is not None:
            payload["target_cycle"] = target_cycle
        self.emit_timeline_event(
            event_type="issue_post_review_action",
            payload=payload,
            issue_index=issue_index,
        )
        self._write()

    def clear_post_review_action(self, issue_index: int) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["post_review_action"] = None
        task_entry["post_review_target_cycle"] = None
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="issue_post_review_action",
            payload={"action": None},
            issue_index=issue_index,
        )
        self._write()

    def record_issue_failure(
        self,
        issue_index: int,
        *,
        failure_category: str | None,
        failure_message: str | None,
        stage_name: str | None = None,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        if self._stage_is_parent_scoped(stage_name or ""):
            group_entry = self._issue_group_entry(issue_index)
            group_entry["parent_failure_category"] = failure_category
            group_entry["parent_failure_message"] = failure_message
            issue_entry["failure_category"] = failure_category
            issue_entry["failure_message"] = failure_message
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            task_entry["failure_category"] = failure_category
            task_entry["failure_message"] = failure_message
            self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="failure",
            payload={
                "scope": "issue",
                "failure_category": failure_category,
                "failure_message": failure_message,
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self._write()

    def record_budget_check(self, issue_index: int, decision: BudgetDecision) -> None:
        issue_entry = self._issue_entry(issue_index)
        parent_scoped = self._stage_is_parent_scoped(decision.stage_name)
        if parent_scoped:
            budget_checks = self._parent_budget_checks(issue_index)
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            budget_checks_value = task_entry.setdefault("budget_checks", [])
            if not isinstance(budget_checks_value, list):
                raise TypeError("manifest issue budget_checks must be a list")
            budget_checks = budget_checks_value
        budget_checks.append(
            {
                "timing": decision.timing,
                "stage_name": decision.stage_name,
                "scope": decision.scope,
                "metric": decision.metric,
                "status": decision.status,
                "observed": decision.observed,
                "limit": decision.limit,
                "message": decision.message,
            }
        )
        if not parent_scoped:
            self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="budget_check",
            payload={
                "timing": decision.timing,
                "scope": decision.scope,
                "metric": decision.metric,
                "status": decision.status,
                "observed": decision.observed,
                "limit": decision.limit,
                "message": decision.message,
            },
            issue_index=issue_index,
            stage_name=decision.stage_name,
        )
        self._write()

    def record_quality_gate_result(
        self,
        issue_index: int,
        *,
        cycle_number: int = 1,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        summary_json_path: Path | None = None,
        summary_markdown_path: Path | None = None,
        exit_code: int,
        elapsed_seconds: float,
        status: str,
    ) -> None:
        result: dict[str, object] = {
            "cycle_number": cycle_number,
            "command": command,
            "stdout_path": self._relative_path(stdout_path),
            "stderr_path": self._relative_path(stderr_path),
            "exit_code": exit_code,
            "elapsed_time_seconds": elapsed_seconds,
            "status": status,
        }
        if summary_json_path is not None:
            result["summary_json_path"] = self._relative_path(summary_json_path)
        if summary_markdown_path is not None:
            result["summary_markdown_path"] = self._relative_path(summary_markdown_path)
        self.quality_gate_results(issue_index).append(result)
        issue_entry = self._issue_entry(issue_index)
        self._sync_issue_entry_from_task(issue_entry)
        payload = {
            "validator": "quality_gate",
            "cycle_number": cycle_number,
            "command": command,
            "stdout_path": self._relative_path(stdout_path),
            "stderr_path": self._relative_path(stderr_path),
            "exit_code": exit_code,
            "elapsed_time_seconds": elapsed_seconds,
            "status": status,
        }
        if summary_json_path is not None:
            payload["summary_json_path"] = self._relative_path(summary_json_path)
        if summary_markdown_path is not None:
            payload["summary_markdown_path"] = self._relative_path(
                summary_markdown_path
            )
        self.emit_timeline_event(
            event_type="validation",
            payload=payload,
            issue_index=issue_index,
            stage_name="quality_gates",
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name="quality_gates",
            artifact_type="quality_gate_stdout",
            path=stdout_path,
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name="quality_gates",
            artifact_type="quality_gate_stderr",
            path=stderr_path,
        )
        if summary_json_path is not None:
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name="quality_gates",
                artifact_type="quality_gate_summary_json",
                path=summary_json_path,
            )
        if summary_markdown_path is not None:
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name="quality_gates",
                artifact_type="quality_gate_summary_markdown",
                path=summary_markdown_path,
            )
        try:
            stage_entry = self._stage_entry(issue_index, "quality_gates")
        except KeyError:
            stage_entry = None
        if isinstance(stage_entry, dict):
            checkpoint_path = self.stage_artifact_path(
                issue_index, "quality_gates", "checkpoints"
            )
            if checkpoint_path is not None:
                with checkpoint_path.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "command": command,
                                "cycle_number": cycle_number,
                                "elapsed_time_seconds": elapsed_seconds,
                                "exit_code": exit_code,
                                "status": status,
                                "stderr_path": self._relative_path(stderr_path),
                                "stdout_path": self._relative_path(stdout_path),
                                "summary_json_path": (
                                    self._relative_path(summary_json_path)
                                    if summary_json_path is not None
                                    else None
                                ),
                                "summary_markdown_path": (
                                    self._relative_path(summary_markdown_path)
                                    if summary_markdown_path is not None
                                    else None
                                ),
                            },
                            sort_keys=True,
                        )
                        + "\n"
                    )
                self._record_stage_artifact(
                    stage_entry=stage_entry,
                    artifact_name=f"gate_{len(self.quality_gate_results(issue_index)):02d}_stdout",
                    artifact_path=stdout_path,
                )
                self._record_stage_artifact(
                    stage_entry=stage_entry,
                    artifact_name=f"gate_{len(self.quality_gate_results(issue_index)):02d}_stderr",
                    artifact_path=stderr_path,
                )
                if summary_json_path is not None:
                    self._record_stage_artifact(
                        stage_entry=stage_entry,
                        artifact_name=f"gate_{len(self.quality_gate_results(issue_index)):02d}_summary_json",
                        artifact_path=summary_json_path,
                    )
                if summary_markdown_path is not None:
                    self._record_stage_artifact(
                        stage_entry=stage_entry,
                        artifact_name=f"gate_{len(self.quality_gate_results(issue_index)):02d}_summary_md",
                        artifact_path=summary_markdown_path,
                    )
        self._refresh_cycle_model_recovery_summaries(issue_index, cycle_number)
        self._write()

    def record_stage_start(
        self,
        issue_index: int,
        *,
        stage_name: str,
        stage_kind: str = "model",
        selected_model: str | None = None,
        cycle_number: int = 1,
        attempt_dir: Path | None = None,
        artifacts: dict[str, Path] | None = None,
        prompt_snapshot: Path | None = None,
        raw_output: Path | None = None,
        attempt_number: int = 1,
    ) -> None:
        if artifacts is None:
            if prompt_snapshot is None or raw_output is None:
                raise TypeError(
                    "record_stage_start requires artifacts or prompt/raw output paths"
                )
            inferred_attempt_dir = attempt_dir or prompt_snapshot.parent
            artifacts = {
                "input": inferred_attempt_dir / "input.json",
                "prompt": prompt_snapshot,
                "output": raw_output,
            }
            attempt_dir = inferred_attempt_dir
        elif attempt_dir is None:
            raise TypeError("record_stage_start requires attempt_dir with artifacts")
        stage_entry = {
            "stage_name": stage_name,
            "stage_kind": stage_kind,
            "cycle_number": cycle_number,
            "attempt_number": attempt_number,
            "attempt_dir": self._relative_path(attempt_dir),
            "artifacts": {
                name: self._relative_path(path) for name, path in artifacts.items()
            },
            "selected_model": selected_model,
            "final_report_text": None,
            "parsed_report": None,
            "token_usage": None,
            "elapsed_time_seconds": None,
            "postconditions": [],
            "backend_return_code": None,
            "failure_category": None,
            "failure_message": None,
            "started_at": _utc_now(),
            "finished_at": None,
            "status": "running",
        }
        self._stage_entries_for_stage(issue_index, stage_name).append(stage_entry)
        if not self._stage_is_parent_scoped(stage_name):
            self._sync_issue_entry_from_task(self._issue_entry(issue_index))
        self.emit_timeline_event(
            event_type="stage_start",
            payload={
                "stage_kind": stage_kind,
                "attempt_number": attempt_number,
                "cycle_number": cycle_number,
                "attempt_dir": self._relative_path(attempt_dir),
                "artifacts": {
                    name: self._relative_path(path) for name, path in artifacts.items()
                },
                "selected_model": selected_model,
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        for artifact_name, path in artifacts.items():
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name=stage_name,
                artifact_type=artifact_name,
                path=path,
            )
        self.record_pipeline_cursor(
            issue_index,
            stage_name=stage_name,
            status="running",
            attempt_number=attempt_number,
            cycle_number=cycle_number,
        )
        self._write()

    def record_stage_artifact(
        self,
        issue_index: int,
        *,
        stage_name: str,
        artifact_name: str,
        artifact_path: Path,
    ) -> None:
        stage_entry = self._stage_entry(issue_index, stage_name)
        self._record_stage_artifact(
            stage_entry=stage_entry,
            artifact_name=artifact_name,
            artifact_path=artifact_path,
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name=stage_name,
            artifact_type=artifact_name,
            path=artifact_path,
        )
        if not self._stage_is_parent_scoped(stage_name):
            self._sync_issue_entry_from_task(self._issue_entry(issue_index))
        self._write()

    def record_stage_finish(
        self,
        issue_index: int,
        *,
        stage_name: str,
        status: str,
        returncode: int | None,
        final_report_text: str | None,
        parsed_report: object | None,
        usage: UsageTotals | None,
        elapsed_seconds: float | None,
        canonical_commit: str | None = None,
        failure_category: str | None = None,
        failure_message: str | None = None,
    ) -> None:
        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_entry["status"] = status
        stage_entry["backend_return_code"] = returncode
        stage_entry["final_report_text"] = final_report_text
        stage_entry["parsed_report"] = self._serialize_parsed_report(parsed_report)
        stage_entry["token_usage"] = None if usage is None else asdict(usage)
        stage_entry["elapsed_time_seconds"] = elapsed_seconds
        stage_entry["failure_category"] = failure_category
        stage_entry["failure_message"] = failure_message
        stage_entry["finished_at"] = _utc_now()

        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        if attempt_dir is not None:
            store = StageArtifactStore(attempt_dir)
            if final_report_text is not None:
                final_report_path = store.write_text(
                    "final-report.txt", final_report_text, atomic=True
                )
                self._record_stage_artifact(
                    stage_entry=stage_entry,
                    artifact_name="final_report",
                    artifact_path=final_report_path,
                )
                self._emit_artifact_event(
                    issue_index=issue_index,
                    stage_name=stage_name,
                    artifact_type="final_report",
                    path=final_report_path,
                )
            serialized_report = self._serialize_parsed_report(parsed_report)
            if isinstance(serialized_report, dict):
                parsed_report_path = store.write_json(
                    "parsed-report.json", serialized_report, atomic=True
                )
                self._record_stage_artifact(
                    stage_entry=stage_entry,
                    artifact_name="parsed_report",
                    artifact_path=parsed_report_path,
                )
                self._emit_artifact_event(
                    issue_index=issue_index,
                    stage_name=stage_name,
                    artifact_type="parsed_report",
                    path=parsed_report_path,
                )
            result_path = store.write_json(
                "result.json", self._stage_result_payload(stage_entry), atomic=True
            )
            self._record_stage_artifact(
                stage_entry=stage_entry,
                artifact_name="result",
                artifact_path=result_path,
            )
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name=stage_name,
                artifact_type="result",
                path=result_path,
            )
            self._write_model_stage_usage_summary(
                issue_index=issue_index,
                stage_name=stage_name,
                stage_entry=stage_entry,
            )
            self._write_model_stage_recovery_summary(
                issue_index=issue_index,
                stage_name=stage_name,
                stage_entry=stage_entry,
            )

        issue_entry = self._issue_entry(issue_index)
        if self._stage_is_parent_scoped(stage_name):
            group_entry = self._issue_group_entry(issue_index)
            group_entry["parent_failure_category"] = failure_category
            group_entry["parent_failure_message"] = failure_message
            issue_entry["failure_category"] = failure_category
            issue_entry["failure_message"] = failure_message
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            task_entry["failure_category"] = failure_category
            task_entry["failure_message"] = failure_message
            if isinstance(parsed_report, ImplementationReport):
                task_entry["implementation_branch"] = parsed_report.branch
                task_entry["implementation_commit"] = canonical_commit
                task_entry["implementation_work_summary"] = parsed_report.changed_files
            elif isinstance(parsed_report, ReviewReport):
                task_entry["review_status"] = "completed"
                task_entry["review_skip_reason"] = None
                task_entry["review_commit"] = parsed_report.base_commit
            self._sync_issue_entry_from_task(issue_entry, task_entry)

        self.emit_timeline_event(
            event_type="stage_finish",
            payload={
                "status": status,
                "returncode": returncode,
                "elapsed_time_seconds": elapsed_seconds,
                "failure_category": failure_category,
                "failure_message": failure_message,
                "token_usage": None if usage is None else asdict(usage),
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        if status == "failed":
            self.emit_timeline_event(
                event_type="failure",
                payload={
                    "scope": "stage",
                    "failure_category": failure_category,
                    "failure_message": failure_message,
                    "status": status,
                    "returncode": returncode,
                },
                issue_index=issue_index,
                stage_name=stage_name,
                )

        attempt_number = stage_entry.get("attempt_number")
        cycle_number = stage_entry.get("cycle_number")
        if isinstance(attempt_number, int) and isinstance(cycle_number, int):
            self.record_pipeline_cursor(
                issue_index,
                stage_name=stage_name,
                status=status,
                attempt_number=attempt_number,
                cycle_number=cycle_number,
            )
        self._write()

    def record_commit_result(
        self,
        issue_index: int,
        *,
        commit_hash: str,
        branch: str,
        changed_files: tuple[str, ...],
        commit_message: str,
        artifact_paths: dict[str, Path],
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["commit_hash"] = commit_hash
        task_entry["commit_branch"] = branch
        task_entry["commit_changed_files"] = list(changed_files)
        task_entry["commit_message"] = commit_message
        task_entry["commit_artifact_paths"] = {
            name: self._relative_path(path) for name, path in artifact_paths.items()
        }
        task_entry["implementation_commit"] = commit_hash
        task_entry["commit_metadata"] = {
            "commit_hash": commit_hash,
            "commit_branch": branch,
            "commit_changed_files": list(changed_files),
            "commit_message": commit_message,
            "commit_artifact_paths": task_entry["commit_artifact_paths"],
        }
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="commit_created",
            payload={
                "commit_hash": commit_hash,
                "branch": branch,
                "changed_files": list(changed_files),
                "artifact_paths": {
                    name: self._relative_path(path)
                    for name, path in artifact_paths.items()
                },
            },
            issue_index=issue_index,
            stage_name="commit",
        )
        self._write()

    def record_review_skipped(
        self,
        issue_index: int,
        *,
        reason: str,
        implementation_commit: str,
        stage_name: str = "implementation",
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        task_entry["review_status"] = "skipped"
        task_entry["review_skip_reason"] = reason
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="review_skipped",
            payload={
                "reason": reason,
                "implementation_commit": implementation_commit,
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self.record_pipeline_cursor(
            issue_index,
            stage_name=stage_name,
            status="skipped",
            attempt_number=self.stage_attempt_count(issue_index, stage_name),
            cycle_number=self.issue_current_cycle(issue_index),
        )
        self._write()

    def record_stage_backend_result(
        self,
        issue_index: int,
        *,
        stage_name: str,
        returncode: int | None,
        final_report_text: str | None,
        usage: UsageTotals | None,
        elapsed_seconds: float | None,
    ) -> None:
        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_entry["backend_return_code"] = returncode
        stage_entry["final_report_text"] = final_report_text
        stage_entry["token_usage"] = None if usage is None else asdict(usage)
        stage_entry["elapsed_time_seconds"] = elapsed_seconds
        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        if attempt_dir is not None and final_report_text is not None:
            final_report_path = StageArtifactStore(attempt_dir).write_text(
                "final-report.txt", final_report_text, atomic=True
            )
            self._record_stage_artifact(
                stage_entry=stage_entry,
                artifact_name="final_report",
                artifact_path=final_report_path,
            )
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name=stage_name,
                artifact_type="final_report",
                path=final_report_path,
            )
        self._write_model_stage_usage_summary(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
        )
        self._write_model_stage_recovery_summary(
            issue_index=issue_index,
            stage_name=stage_name,
            stage_entry=stage_entry,
        )
        self.emit_timeline_event(
            event_type="stage_backend_result",
            payload={
                "returncode": returncode,
                "elapsed_time_seconds": elapsed_seconds,
                "token_usage": None if usage is None else asdict(usage),
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self._write()

    def record_postcondition_result(
        self,
        issue_index: int,
        *,
        stage_name: str,
        status: str,
        category: str,
        message: str,
    ) -> None:
        result = {
            "stage_name": stage_name,
            "status": status,
            "category": category,
            "message": message,
        }
        issue_entry = self._issue_entry(issue_index)
        task_entry = self._task_entry_from_issue_entry(issue_entry)
        postconditions = task_entry.setdefault("postconditions", [])
        if not isinstance(postconditions, list):
            raise TypeError("manifest issue postconditions must be a list")
        postconditions.append(result)

        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_postconditions = stage_entry.setdefault("postconditions", [])
        if not isinstance(stage_postconditions, list):
            raise TypeError("manifest stage postconditions must be a list")
        stage_postconditions.append(result.copy())
        self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="validation",
            payload={
                "validator": "postcondition",
                "status": status,
                "category": category,
                "message": message,
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self._sync_issue_entry_from_task(self._issue_entry(issue_index))
        self._write()

    def load_persisted_stage_backend_result(
        self, issue_index: int, stage_name: str
    ) -> PersistedStageBackendResult | None:
        try:
            stage_entry = self._stage_entry(issue_index, stage_name)
        except KeyError:
            return None
        if stage_entry.get("status") not in {"interrupted", "running"}:
            return None

        attempt_number = stage_entry.get("attempt_number")
        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        prompt_snapshot = self.stage_artifact_path(issue_index, stage_name, "prompt")
        raw_output = self.stage_artifact_path(issue_index, stage_name, "output")
        returncode = stage_entry.get("backend_return_code")
        final_report_text = stage_entry.get("final_report_text")
        usage_value = stage_entry.get("token_usage")
        elapsed_seconds = stage_entry.get("elapsed_time_seconds")
        if (
            not isinstance(attempt_number, int)
            or attempt_dir is None
            or prompt_snapshot is None
            or raw_output is None
            or not isinstance(returncode, int)
            or returncode != 0
            or not isinstance(final_report_text, str)
            or not isinstance(usage_value, dict)
            or not isinstance(elapsed_seconds, int | float)
        ):
            return None

        return PersistedStageBackendResult(
            attempt_number=attempt_number,
            attempt_dir=attempt_dir,
            prompt_snapshot=prompt_snapshot,
            raw_output=raw_output,
            returncode=returncode,
            final_report_text=final_report_text,
            usage=UsageTotals.from_dict(usage_value),
            elapsed_seconds=float(elapsed_seconds),
        )

    def record_stage_interrupted(
        self,
        issue_index: int,
        *,
        stage_name: str,
        failure_message: str,
    ) -> None:
        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_entry["status"] = "interrupted"
        stage_entry["failure_category"] = "interrupted"
        stage_entry["failure_message"] = failure_message
        stage_entry["finished_at"] = _utc_now()

        issue_entry = self._issue_entry(issue_index)
        if self._stage_is_parent_scoped(stage_name):
            group_entry = self._issue_group_entry(issue_index)
            group_entry["parent_failure_category"] = "interrupted"
            group_entry["parent_failure_message"] = failure_message
            issue_entry["failure_category"] = "interrupted"
            issue_entry["failure_message"] = failure_message
        else:
            task_entry = self._task_entry_from_issue_entry(issue_entry)
            task_entry["failure_category"] = "interrupted"
            task_entry["failure_message"] = failure_message
            self._sync_issue_entry_from_task(issue_entry, task_entry)
        self.emit_timeline_event(
            event_type="failure",
            payload={
                "scope": "stage",
                "failure_category": "interrupted",
                "failure_message": failure_message,
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        attempt_dir = self._resolve_recorded_path(stage_entry.get("attempt_dir"))
        if attempt_dir is not None:
            result_path = StageArtifactStore(attempt_dir).write_json(
                "result.json", self._stage_result_payload(stage_entry), atomic=True
            )
            self._record_stage_artifact(
                stage_entry=stage_entry,
                artifact_name="result",
                artifact_path=result_path,
            )
            self._emit_artifact_event(
                issue_index=issue_index,
                stage_name=stage_name,
                artifact_type="result",
                path=result_path,
            )
            self._write_model_stage_usage_summary(
                issue_index=issue_index,
                stage_name=stage_name,
                stage_entry=stage_entry,
            )
            self._write_model_stage_recovery_summary(
                issue_index=issue_index,
                stage_name=stage_name,
                stage_entry=stage_entry,
            )
        attempt_number = stage_entry.get("attempt_number")
        cycle_number = stage_entry.get("cycle_number")
        if isinstance(attempt_number, int) and isinstance(cycle_number, int):
            self.record_pipeline_cursor(
                issue_index,
                stage_name=stage_name,
                status="interrupted",
                attempt_number=attempt_number,
                cycle_number=cycle_number,
            )
        self._write()

    def record_completed_iterations(self, completed: int) -> None:
        self._data["completed_iterations"] = completed
        self.emit_timeline_event(
            event_type="run_progress",
            payload={"completed_iterations": completed},
        )
        self._write()

    def mark_running(self) -> None:
        self._data["status"] = "running"
        self._data["finished_at"] = None
        self.emit_timeline_event(
            event_type="run_status",
            payload={"status": "running", "finished_at": None},
        )
        self._write()

    def mark_finished(
        self,
        *,
        status: str,
        completed_iterations: int,
        failure_category: str | None = None,
        failure_message: str | None = None,
    ) -> None:
        self._data["status"] = status
        self._data["completed_iterations"] = completed_iterations
        self._data["finished_at"] = _utc_now()
        self._data["failure_category"] = failure_category
        self._data["failure_message"] = failure_message
        self.emit_timeline_event(
            event_type=("failure" if status != "completed" else "run_status"),
            payload={
                "status": status,
                "completed_iterations": completed_iterations,
                "failure_category": failure_category,
                "failure_message": failure_message,
                "finished_at": self._data["finished_at"],
            },
        )
        self._write()

    def _serialize_parsed_report(self, parsed_report: object | None) -> object | None:
        if parsed_report is None:
            return None
        if is_dataclass(parsed_report):
            return asdict(cast(Any, parsed_report))
        return str(parsed_report)

    def _stage_result_payload(self, stage_entry: dict[str, object]) -> dict[str, Any]:
        return {
            "attempt_dir": stage_entry.get("attempt_dir"),
            "attempt_number": stage_entry.get("attempt_number"),
            "artifacts": stage_entry.get("artifacts"),
            "backend_return_code": stage_entry.get("backend_return_code"),
            "cycle_number": stage_entry.get("cycle_number"),
            "elapsed_time_seconds": stage_entry.get("elapsed_time_seconds"),
            "failure_category": stage_entry.get("failure_category"),
            "failure_message": stage_entry.get("failure_message"),
            "finished_at": stage_entry.get("finished_at"),
            "parsed_report": stage_entry.get("parsed_report"),
            "selected_model": stage_entry.get("selected_model"),
            "stage_kind": stage_entry.get("stage_kind"),
            "stage_name": stage_entry.get("stage_name"),
            "started_at": stage_entry.get("started_at"),
            "status": stage_entry.get("status"),
            "token_usage": stage_entry.get("token_usage"),
        }
