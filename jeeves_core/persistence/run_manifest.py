from __future__ import annotations

import importlib
import json
import os
import uuid
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.core.redaction import Redactor, build_redactor
from jeeves_core.core.reports import ImplementationReport, ReviewReport, UsageTotals
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    issue_provider_ref_to_dict,
)
from jeeves_core.issues.locks import IssueLockLease
from jeeves_core.issues.tracker import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    acceptance_criteria_items_from_mapping_list,
    acceptance_origin_for_provider_type,
    active_acceptance_criteria_items,
    bootstrap_acceptance_criteria_records,
    manifest_acceptance_criteria_records,
    reconcile_acceptance_criteria_records,
)
from jeeves_core.persistence.timeline import TimelineWriter

if TYPE_CHECKING:
    from jeeves_core.core.budgets import BudgetDecision


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def issue_machine_status(state: str) -> str:
    return {
        "selected": "selected",
        "implementation_running": "in_progress",
        "implementation_done": "completed",
        "review_running": "in_progress",
        "review_done": "reviewed",
        "failed": "failed",
        "interrupted": "interrupted",
    }.get(state, state)


def _serialize_acceptance_criteria_items(
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
) -> list[dict[str, object]]:
    return [asdict(item) for item in acceptance_criteria_items]


def _serialize_acceptance_records(
    acceptance_records: tuple[AcceptanceCriterionRecord, ...],
) -> list[dict[str, object]]:
    return [asdict(record) for record in acceptance_records]


def _json_safe_value(value: object) -> object:
    if is_dataclass(value):
        return {
            "__type__": "dataclass",
            "module": type(value).__module__,
            "qualname": type(value).__qualname__,
            "fields": {
                field.name: _json_safe_value(getattr(value, field.name))
                for field in fields(value)
            },
        }
    if isinstance(value, Path):
        return {"__type__": "path", "value": str(value)}
    if isinstance(value, tuple):
        return {
            "__type__": "tuple",
            "items": [_json_safe_value(item) for item in value],
        }
    if isinstance(value, list):
        return [_json_safe_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe_value(item) for key, item in value.items()}
    return value


def _restore_json_safe_value(value: object) -> object:
    if isinstance(value, dict):
        value_type = value.get("__type__")
        if value_type == "path":
            raw_path = value.get("value")
            if not isinstance(raw_path, str) or not raw_path:
                raise TypeError("manifest issue source path value must be non-empty")
            return Path(raw_path)
        if value_type == "tuple":
            raw_items = value.get("items")
            if not isinstance(raw_items, list):
                raise TypeError("manifest issue source tuple items must be a list")
            return tuple(_restore_json_safe_value(item) for item in raw_items)
        if value_type == "dataclass":
            module_name = value.get("module")
            qualname = value.get("qualname")
            raw_fields = value.get("fields")
            if not isinstance(module_name, str) or not module_name:
                raise TypeError("manifest dataclass module must be a non-empty string")
            if not isinstance(qualname, str) or not qualname:
                raise TypeError(
                    "manifest dataclass qualname must be a non-empty string"
                )
            if not isinstance(raw_fields, dict):
                raise TypeError("manifest dataclass fields must be an object")
            dataclass_type: Any = importlib.import_module(module_name)
            for attribute in qualname.split("."):
                if attribute == "<locals>":
                    raise TypeError(
                        "manifest dataclass qualname cannot contain <locals>"
                    )
                dataclass_type = getattr(dataclass_type, attribute)
            if not isinstance(dataclass_type, type) or not is_dataclass(dataclass_type):
                raise TypeError("manifest dataclass class must be a dataclass type")
            return cast(
                Any,
                dataclass_type(
                    **{
                        str(field_name): _restore_json_safe_value(field_value)
                        for field_name, field_value in raw_fields.items()
                    }
                ),
            )
        return {str(key): _restore_json_safe_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_json_safe_value(item) for item in value]
    return value


def serialize_issue_source_config(issue_source: IssueSourceConfig) -> dict[str, object]:
    if not is_dataclass(issue_source):
        raise TypeError("issue source must be a dataclass instance")
    return {
        "module": type(issue_source).__module__,
        "qualname": type(issue_source).__qualname__,
        "fields": {
            field.name: _json_safe_value(getattr(issue_source, field.name))
            for field in fields(issue_source)
        },
    }


def deserialize_issue_source_config(payload: object) -> IssueSourceConfig:
    if not isinstance(payload, dict):
        raise TypeError("manifest issue source entry must be an object")
    module_name = payload.get("module")
    qualname = payload.get("qualname")
    fields = payload.get("fields")
    if not isinstance(module_name, str) or not module_name:
        raise TypeError("manifest issue source module must be a non-empty string")
    if not isinstance(qualname, str) or not qualname:
        raise TypeError("manifest issue source qualname must be a non-empty string")
    if not isinstance(fields, dict):
        raise TypeError("manifest issue source fields must be an object")
    issue_source_class: Any = importlib.import_module(module_name)
    for attribute in qualname.split("."):
        if attribute == "<locals>":
            raise TypeError("manifest issue source qualname cannot contain <locals>")
        issue_source_class = getattr(issue_source_class, attribute)
    if not isinstance(issue_source_class, type) or not issubclass(
        issue_source_class, IssueSourceConfig
    ):
        raise TypeError(
            "manifest issue source class must be an IssueSourceConfig subclass"
        )
    restored_fields = {
        str(field_name): _restore_json_safe_value(field_value)
        for field_name, field_value in fields.items()
    }
    issue_source_factory = cast(Any, issue_source_class)
    return cast(IssueSourceConfig, issue_source_factory(**restored_fields))


@dataclass(frozen=True)
class PersistedStageBackendResult:
    attempt_number: int
    prompt_snapshot: Path
    raw_output: Path
    returncode: int
    final_report_text: str
    usage: UsageTotals
    elapsed_seconds: float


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

    def _resolve_recorded_path(self, path_value: object) -> Path | None:
        if not isinstance(path_value, str) or not path_value:
            return None
        path = Path(path_value)
        if path.is_absolute():
            return path
        return self._artifact_dir / path

    def _issues(self) -> list[dict[str, object]]:
        return self._data["selected_issues"]  # type: ignore[return-value]

    def _issue_context(self, issue_index: int | None) -> tuple[int | None, str | None]:
        if issue_index is None:
            return None, None
        issue_entry = self._issue_entry(issue_index)
        iteration_number = issue_entry.get("iteration_number")
        issue_title = issue_entry.get("issue_title")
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
    def run_id(self) -> str:
        value = self._data.get("run_id")
        if isinstance(value, str):
            return value
        raise TypeError("manifest run_id must be a string")

    def _issue_entry(self, issue_index: int) -> dict[str, object]:
        return self._issues()[issue_index]

    def _stage_entries(self, issue_index: int) -> list[dict[str, object]]:
        return self._issue_entry(issue_index)["stages"]  # type: ignore[return-value]

    def quality_gate_results(self, issue_index: int) -> list[dict[str, object]]:
        issue_entry = self._issue_entry(issue_index)
        quality_gates = issue_entry.setdefault("quality_gates", [])
        if not isinstance(quality_gates, list):
            raise TypeError("manifest issue quality_gates must be a list")
        return quality_gates

    def _stage_entry(self, issue_index: int, stage_name: str) -> dict[str, object]:
        for stage_entry in reversed(self._stage_entries(issue_index)):
            if stage_entry["stage_name"] == stage_name:
                return stage_entry
        raise KeyError(stage_name)

    def stage_attempt_count(self, issue_index: int, stage_name: str) -> int:
        return sum(
            1
            for stage_entry in self._stage_entries(issue_index)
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
            "current_issue_cycle": 1,
            "max_issue_cycles": max_issue_cycles,
            "remaining_issue_cycles": max_issue_cycles - 1,
            "post_review_action": None,
            "post_review_target_cycle": None,
            "worktree_branch": worktree_branch,
            "worktree_path": (
                None if worktree_path is None else self._relative_path(worktree_path)
            ),
            "acceptance_state": _serialize_acceptance_records(acceptance_records),
            "acceptance_criteria_items": _serialize_acceptance_criteria_items(
                active_acceptance_criteria_items(acceptance_records)
                if acceptance_records
                else acceptance_criteria_items
            ),
            "source_acceptance_criteria_items": _serialize_acceptance_criteria_items(
                acceptance_criteria_items
            ),
            "acceptance_issue_status": acceptance_issue_status,
            "implementation_branch": None,
            "implementation_commit": None,
            "review_commit": None,
            "postconditions": [],
            "failure_category": None,
            "failure_message": None,
            "budget_checks": [],
            "quality_gates": [],
            "stages": [],
        }
        if issue_ref is not None:
            issue_entry["provider_ref"] = issue_provider_ref_to_dict(issue_ref)
            issue_entry["display_ref"] = issue_ref.display_ref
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

    def record_issue_acceptance_criteria(
        self,
        issue_index: int,
        *,
        acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
        acceptance_issue_status: str | None = None,
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        previous_source_items = acceptance_criteria_items_from_mapping_list(
            issue_entry.get("source_acceptance_criteria_items")
        )
        acceptance_records = reconcile_acceptance_criteria_records(
            self.issue_acceptance_records(issue_index),
            acceptance_criteria_items,
            issue_status=acceptance_issue_status,
            previous_source_items=previous_source_items,
        )
        issue_entry["acceptance_state"] = _serialize_acceptance_records(
            acceptance_records
        )
        issue_entry["acceptance_criteria_items"] = _serialize_acceptance_criteria_items(
            active_acceptance_criteria_items(acceptance_records)
        )
        issue_entry["source_acceptance_criteria_items"] = (
            _serialize_acceptance_criteria_items(acceptance_criteria_items)
        )
        issue_entry["acceptance_issue_status"] = acceptance_issue_status
        self._write()

    def issue_acceptance_records(
        self, issue_index: int
    ) -> tuple[AcceptanceCriterionRecord, ...]:
        issue_entry = self._issue_entry(issue_index)
        issue_provider_type = issue_entry.get("issue_provider_type")
        acceptance_issue_status = issue_entry.get("acceptance_issue_status")
        return manifest_acceptance_criteria_records(
            issue_entry.get("acceptance_state"),
            compatibility_items=issue_entry.get("acceptance_criteria_items"),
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
        issue_entry["acceptance_state"] = _serialize_acceptance_records(
            acceptance_records
        )
        issue_entry["acceptance_criteria_items"] = _serialize_acceptance_criteria_items(
            active_acceptance_criteria_items(acceptance_records)
        )
        self._write()

    def emit_timeline_event(
        self,
        *,
        event_type: str,
        payload: dict[str, object],
        issue_index: int | None = None,
        stage_name: str | None = None,
    ) -> None:
        iteration_number, issue_title = self._issue_context(issue_index)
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

    def record_issue_state(self, issue_index: int, state: str) -> None:
        issue_entry = self._issue_entry(issue_index)
        issue_entry["current_state"] = state
        status_history = issue_entry.setdefault("status_history", [])
        if not isinstance(status_history, list):
            raise TypeError("manifest issue status_history must be a list")
        status_history.append(
            {
                "state": state,
                "machine_status": issue_machine_status(state),
                "recorded_at": _utc_now(),
            }
        )
        if state in {"review_done", "failed", "interrupted"}:
            issue_entry["final_state"] = state
        else:
            issue_entry["final_state"] = None
        self.emit_timeline_event(
            event_type="issue_state",
            payload={"state": state},
            issue_index=issue_index,
        )
        self._write()

    def issue_current_cycle(self, issue_index: int) -> int:
        value = self._issue_entry(issue_index).get("current_issue_cycle", 1)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return 1

    def issue_max_cycles(self, issue_index: int) -> int:
        value = self._issue_entry(issue_index).get("max_issue_cycles", 1)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return int(value)
        return 1

    def issue_remaining_cycles(self, issue_index: int) -> int:
        value = self._issue_entry(issue_index).get("remaining_issue_cycles")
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
        next_cycle = self.issue_current_cycle(issue_index) + 1
        max_cycles = self.issue_max_cycles(issue_index)
        issue_entry["current_issue_cycle"] = next_cycle
        issue_entry["remaining_issue_cycles"] = max(max_cycles - next_cycle, 0)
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
        value = self._issue_entry(issue_index).get("post_review_action")
        return value if isinstance(value, str) and value else None

    def issue_post_review_target_cycle(self, issue_index: int) -> int | None:
        value = self._issue_entry(issue_index).get("post_review_target_cycle")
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
        issue_entry["post_review_action"] = action
        issue_entry["post_review_target_cycle"] = target_cycle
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
        issue_entry["post_review_action"] = None
        issue_entry["post_review_target_cycle"] = None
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
    ) -> None:
        issue_entry = self._issue_entry(issue_index)
        issue_entry["failure_category"] = failure_category
        issue_entry["failure_message"] = failure_message
        self.emit_timeline_event(
            event_type="failure",
            payload={
                "scope": "issue",
                "failure_category": failure_category,
                "failure_message": failure_message,
            },
            issue_index=issue_index,
        )
        self._write()

    def record_budget_check(self, issue_index: int, decision: BudgetDecision) -> None:
        issue_entry = self._issue_entry(issue_index)
        budget_checks_value = issue_entry.setdefault("budget_checks", [])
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
        exit_code: int,
        elapsed_seconds: float,
        status: str,
    ) -> None:
        self.quality_gate_results(issue_index).append(
            {
                "cycle_number": cycle_number,
                "command": command,
                "stdout_path": self._relative_path(stdout_path),
                "stderr_path": self._relative_path(stderr_path),
                "exit_code": exit_code,
                "elapsed_time_seconds": elapsed_seconds,
                "status": status,
            }
        )
        self.emit_timeline_event(
            event_type="validation",
            payload={
                "validator": "quality_gate",
                "cycle_number": cycle_number,
                "command": command,
                "stdout_path": self._relative_path(stdout_path),
                "stderr_path": self._relative_path(stderr_path),
                "exit_code": exit_code,
                "elapsed_time_seconds": elapsed_seconds,
                "status": status,
            },
            issue_index=issue_index,
            stage_name="implementation",
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name="implementation",
            artifact_type="quality_gate_stdout",
            path=stdout_path,
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name="implementation",
            artifact_type="quality_gate_stderr",
            path=stderr_path,
        )
        self._write()

    def record_stage_start(
        self,
        issue_index: int,
        *,
        stage_name: str,
        cycle_number: int = 1,
        prompt_snapshot: Path,
        raw_output: Path,
        attempt_number: int = 1,
    ) -> None:
        self._stage_entries(issue_index).append(
            {
                "stage_name": stage_name,
                "cycle_number": cycle_number,
                "attempt_number": attempt_number,
                "prompt_snapshot_path": self._relative_path(prompt_snapshot),
                "raw_output_path": self._relative_path(raw_output),
                "final_report_text": None,
                "parsed_report": None,
                "token_usage": None,
                "elapsed_time_seconds": None,
                "postconditions": [],
                "backend_return_code": None,
                "failure_category": None,
                "failure_message": None,
                "status": "running",
            }
        )
        self.emit_timeline_event(
            event_type="stage_start",
            payload={
                "attempt_number": attempt_number,
                "cycle_number": cycle_number,
                "prompt_snapshot_path": self._relative_path(prompt_snapshot),
                "raw_output_path": self._relative_path(raw_output),
            },
            issue_index=issue_index,
            stage_name=stage_name,
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name=stage_name,
            artifact_type="prompt_snapshot",
            path=prompt_snapshot,
        )
        self._emit_artifact_event(
            issue_index=issue_index,
            stage_name=stage_name,
            artifact_type="raw_output",
            path=raw_output,
        )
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

        issue_entry = self._issue_entry(issue_index)
        issue_entry["failure_category"] = failure_category
        issue_entry["failure_message"] = failure_message
        if isinstance(parsed_report, ImplementationReport):
            issue_entry["implementation_branch"] = parsed_report.branch
            issue_entry["implementation_commit"] = (
                canonical_commit
                if canonical_commit is not None
                else parsed_report.commit
            )
        elif isinstance(parsed_report, ReviewReport):
            issue_entry["review_commit"] = parsed_report.reviewed_commit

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
        postconditions = issue_entry.setdefault("postconditions", [])
        if not isinstance(postconditions, list):
            raise TypeError("manifest issue postconditions must be a list")
        postconditions.append(result)

        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_postconditions = stage_entry.setdefault("postconditions", [])
        if not isinstance(stage_postconditions, list):
            raise TypeError("manifest stage postconditions must be a list")
        stage_postconditions.append(result.copy())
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
        self._write()

    def load_persisted_stage_backend_result(
        self, issue_index: int, stage_name: str
    ) -> PersistedStageBackendResult | None:
        try:
            stage_entry = self._stage_entry(issue_index, stage_name)
        except KeyError:
            return None
        if stage_entry.get("status") != "interrupted":
            return None

        attempt_number = stage_entry.get("attempt_number")
        prompt_snapshot = self._resolve_recorded_path(
            stage_entry.get("prompt_snapshot_path")
        )
        raw_output = self._resolve_recorded_path(stage_entry.get("raw_output_path"))
        returncode = stage_entry.get("backend_return_code")
        final_report_text = stage_entry.get("final_report_text")
        usage_value = stage_entry.get("token_usage")
        elapsed_seconds = stage_entry.get("elapsed_time_seconds")
        if (
            not isinstance(attempt_number, int)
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

        issue_entry = self._issue_entry(issue_index)
        issue_entry["failure_category"] = "interrupted"
        issue_entry["failure_message"] = failure_message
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
            return asdict(parsed_report)  # type: ignore[arg-type]
        return str(parsed_report)
