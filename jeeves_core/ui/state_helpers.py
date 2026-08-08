from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from jeeves_core.core.observer import AgentTodoItem
from jeeves_core.core.reports import UsageTotals
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    active_acceptance_criteria_items,
    manifest_acceptance_criteria_records,
)
from jeeves_core.issues.identity import normalized_issue_file

if TYPE_CHECKING:
    from .state import TuiTaskState

TaskStatus = str


def _copy_usage(usage: UsageTotals | None) -> UsageTotals | None:
    if usage is None:
        return None
    return UsageTotals(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        total_tokens=usage.total_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        cache_read_tokens=usage.cache_read_tokens,
    )


def _sum_usage(usages: list[UsageTotals | None]) -> UsageTotals:
    total = UsageTotals()
    for usage in usages:
        if usage is None:
            continue
        total = total + usage
    return total


def _merge_paths(
    existing: tuple[Path, ...], incoming: tuple[Path, ...] | list[Path]
) -> tuple[Path, ...]:
    merged = list(existing)
    seen = {path for path in existing}
    for path in incoming:
        if path in seen:
            continue
        merged.append(path)
        seen.add(path)
    return tuple(merged)


def _merge_strings(
    existing: tuple[str, ...], incoming: tuple[str, ...] | list[str]
) -> tuple[str, ...]:
    merged = list(existing)
    seen = {value for value in existing}
    for value in incoming:
        if value in seen:
            continue
        merged.append(value)
        seen.add(value)
    return tuple(merged)


def _resolve_manifest_path(artifact_dir: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return artifact_dir / path


def _task_identity_key(
    issue_file: Path,
    *,
    provider_issue_id: str | None = None,
    issue_heading: str | None = None,
    issue_title: str | None = None,
) -> str:
    if provider_issue_id:
        return f"provider\0{provider_issue_id}"
    if issue_heading:
        suffix = f"heading\0{issue_heading}"
    elif issue_title:
        suffix = f"title\0{issue_title}"
    else:
        suffix = "file"
    return f"{normalized_issue_file(issue_file)}\0{suffix}"


def _task_identity_candidates(
    issue_files: tuple[Path, ...],
    *,
    provider_issue_id: str | None = None,
    issue_heading: str | None = None,
    issue_title: str | None = None,
) -> tuple[str, ...]:
    keys: list[str] = []
    if provider_issue_id:
        identity_issue_file = issue_files[0] if issue_files else Path(".")
        keys.append(
            _task_identity_key(
                identity_issue_file,
                provider_issue_id=provider_issue_id,
            )
        )
    keys.extend(
        _task_identity_key(
            issue_file,
            issue_heading=issue_heading,
            issue_title=issue_title,
        )
        for issue_file in issue_files
    )
    return tuple(dict.fromkeys(keys))


def _task_identity_keys_for_task(task: TuiTaskState) -> tuple[str, ...]:
    keys: list[str] = []
    if task.provider_issue_id:
        keys.append(
            _task_identity_key(
                task.issue_file,
                provider_issue_id=task.provider_issue_id,
            )
        )
    for issue_file in _merge_paths((task.issue_file,), task.issue_file_aliases):
        if task.issue_heading is not None:
            keys.append(
                _task_identity_key(
                    issue_file,
                    issue_heading=task.issue_heading,
                )
            )
        if task.issue_heading is None and task.issue_title:
            keys.append(_task_identity_key(issue_file, issue_title=task.issue_title))
        for issue_title in task.issue_title_aliases:
            keys.append(_task_identity_key(issue_file, issue_title=issue_title))
        if task.issue_heading is None and not task.issue_title:
            keys.append(_task_identity_key(issue_file))
    return tuple(dict.fromkeys(keys))


def _manifest_issue_file_candidates(
    artifact_dir: Path, issue_entry: dict[str, Any]
) -> tuple[Path, ...]:
    issue_files: tuple[Path, ...] = ()
    for field_name in (
        "workfile_path",
        "execution_issue_file",
        "original_issue_file",
        "issue_file",
    ):
        issue_file = _resolve_manifest_path(artifact_dir, issue_entry.get(field_name))
        if issue_file is None:
            continue
        issue_files = _merge_paths(issue_files, (issue_file,))
    return issue_files


def _usage_from_mapping(value: object) -> UsageTotals | None:
    if not isinstance(value, dict):
        return None
    return UsageTotals(
        input_tokens=int(value.get("input_tokens", 0) or 0),
        output_tokens=int(value.get("output_tokens", 0) or 0),
        reasoning_tokens=int(value.get("reasoning_tokens", 0) or 0),
        total_tokens=int(value.get("total_tokens", 0) or 0),
        cache_write_tokens=int(value.get("cache_write_tokens", 0) or 0),
        cache_read_tokens=int(value.get("cache_read_tokens", 0) or 0),
    )


def _issue_started_finished(status_history: object) -> tuple[str | None, str | None]:
    if not isinstance(status_history, list) or not status_history:
        return None, None
    first = status_history[0]
    last = status_history[-1]
    started_at = first.get("recorded_at") if isinstance(first, dict) else None
    finished_at = last.get("recorded_at") if isinstance(last, dict) else None
    return (
        started_at if isinstance(started_at, str) else None,
        finished_at if isinstance(finished_at, str) else None,
    )


def _task_status_for_issue_state(state: str | None) -> TaskStatus | None:
    if state in {None, "todo"}:
        return None
    if state in {
        "selected",
        "planning_running",
        "planning_done",
        "implementation_running",
        "implementation_done",
        "quality_gates_running",
        "quality_gates_done",
        "review_running",
        "commit_running",
    }:
        return "in_progress"
    if state in {"review_done", "review_skipped", "commit_done"}:
        return "completed"
    if state == "failed":
        return "failed"
    if state == "interrupted":
        return "interrupted"
    return state


def _acceptance_items_from_mapping_list(
    issue_entry: object,
) -> tuple[AcceptanceCriterionItem, ...]:
    if not isinstance(issue_entry, dict):
        return ()
    return active_acceptance_criteria_items(
        manifest_acceptance_criteria_records(
            issue_entry.get("acceptance_state"),
            compatibility_items=issue_entry.get("acceptance_criteria_items"),
            issue_provider_type=(
                issue_entry.get("issue_provider_type")
                if isinstance(issue_entry.get("issue_provider_type"), str)
                else None
            ),
            issue_status=(
                issue_entry.get("acceptance_issue_status")
                if isinstance(issue_entry.get("acceptance_issue_status"), str)
                else None
            ),
        )
    )


def _acceptance_records_from_mapping_list(
    issue_entry: object,
) -> tuple[AcceptanceCriterionRecord, ...]:
    if not isinstance(issue_entry, dict):
        return ()
    return manifest_acceptance_criteria_records(
        issue_entry.get("acceptance_state"),
        compatibility_items=issue_entry.get("acceptance_criteria_items"),
        issue_provider_type=(
            issue_entry.get("issue_provider_type")
            if isinstance(issue_entry.get("issue_provider_type"), str)
            else None
        ),
        issue_status=(
            issue_entry.get("acceptance_issue_status")
            if isinstance(issue_entry.get("acceptance_issue_status"), str)
            else None
        ),
    )


def _has_persisted_acceptance_state(issue_entry: object) -> bool:
    if not isinstance(issue_entry, dict):
        return False
    acceptance_state = issue_entry.get("acceptance_state")
    return isinstance(acceptance_state, list)


def _mapping_int(issue_entry: object, field_name: str) -> int | None:
    if not isinstance(issue_entry, dict):
        return None
    value = issue_entry.get(field_name)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return None


def _acceptance_counts(
    items: tuple[AcceptanceCriterionItem, ...],
) -> tuple[int, int]:
    return sum(1 for item in items if item.checked), len(items)


def _timeline_todos(value: object) -> tuple[AgentTodoItem, ...]:
    if not isinstance(value, list):
        return ()

    items: list[AgentTodoItem] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content:
            continue
        status = item.get("status")
        priority = item.get("priority")
        items.append(
            AgentTodoItem(
                content=content,
                status=status if isinstance(status, str) else None,
                priority=priority if isinstance(priority, str) else None,
            )
        )
    return tuple(items)


def _should_refresh_acceptance_for_issue_state(state: str | None) -> bool:
    return state in {
        "implementation_done",
        "quality_gates_done",
        "review_done",
        "failed",
        "interrupted",
    }
