from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from jeeves_core.cli.args import (
    config_from_resume_manifest,
    format_path,
    load_resume_manifest,
)
from jeeves_core.core.config import Config
from jeeves_core.core.errors import FailureDetails, die
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    PlannedTaskObserverEntry,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.execution.loop import issue_lock_manager
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    active_acceptance_criteria_items,
    manifest_acceptance_criteria_records,
)
from jeeves_core.issues.locks import InspectedIssueLock
from jeeves_core.persistence.run_manifest import RunManifest


def startup_lock_artifact_paths(lock: InspectedIssueLock) -> tuple[Path, ...]:
    artifact_paths = [lock.lock_path]
    if lock.artifact_path is not None:
        artifact_paths.append(lock.artifact_path)
    return tuple(artifact_paths)


def startup_lock_cleanup_reason(lock: InspectedIssueLock) -> str:
    if lock.record is None:
        return "lock file is unreadable or invalid"
    if lock.artifact_path is None or not lock.artifact_path.exists():
        return (
            "recorded artifact path is missing; inspect the lock and remove it "
            "manually before retrying"
        )
    return lock.stale_reason or "manual inspection required"


def format_startup_lock_audit_entry(lock: InspectedIssueLock) -> str:
    lock_label = format_path(lock.lock_path)
    if lock.record is None:
        return (
            f"- {lock_label}: lock file is unreadable or invalid; inspect it and "
            "repair or remove it manually before retrying"
        )

    artifact_label = (
        format_path(lock.artifact_path) if lock.artifact_path is not None else "unknown"
    )
    issue_label = lock.record.display_label
    workfile_label = format_path(Path(lock.record.issue_file))
    return (
        f'- {lock_label}: issue "{issue_label}" run '
        f"{lock.record.run_id} pid {lock.record.process_id} host "
        f"{lock.record.hostname} started {lock.record.started_at} "
        f"artifact {artifact_label} workfile {workfile_label}; "
        f"{startup_lock_cleanup_reason(lock)}"
    )


@dataclass(frozen=True)
class StartupRecoveryEntry:
    lock: InspectedIssueLock
    manifest: RunManifest
    config: Config


@dataclass(frozen=True)
class StartupRecoveryQueue:
    recoveries: tuple[StartupRecoveryEntry, ...]
    actionable_locks: tuple[InspectedIssueLock, ...]


def stale_startup_issue_locks(repository_root: Path) -> tuple[InspectedIssueLock, ...]:
    return tuple(
        lock
        for lock in issue_lock_manager(repository_root).inventory()
        if lock.stale_reason is not None
    )


def load_startup_recovery_queue(
    stale_locks: tuple[InspectedIssueLock, ...],
) -> StartupRecoveryQueue:
    queue: list[StartupRecoveryEntry] = []
    actionable_locks: list[InspectedIssueLock] = []
    for lock in stale_locks:
        if (
            lock.record is None
            or lock.artifact_path is None
            or not lock.artifact_path.exists()
        ):
            actionable_locks.append(lock)
            continue
        manifest = load_resume_manifest(lock.artifact_path)
        config = config_from_resume_manifest(
            manifest,
            resume_manifest=manifest.path,
            dry_run=False,
            dry_run_artifact_dir=None,
            on_error=lambda message: die(
                message,
                classification="resume_manifest_invalid",
            ),
        )
        queue.append(StartupRecoveryEntry(lock=lock, manifest=manifest, config=config))
    return StartupRecoveryQueue(
        recoveries=tuple(queue),
        actionable_locks=tuple(actionable_locks),
    )


def audit_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
    stale_locks: tuple[InspectedIssueLock, ...] | None = None,
) -> None:
    stale_locks = stale_locks or stale_startup_issue_locks(repository_root)
    if not stale_locks:
        return
    details = FailureDetails(
        classification="issue_locked",
        message=(
            "startup stale lock audit found actionable locks:\n"
            + "\n".join(format_startup_lock_audit_entry(lock) for lock in stale_locks)
        ),
        artifact_paths=tuple(
            path for lock in stale_locks for path in startup_lock_artifact_paths(lock)
        ),
    )
    for event_type in ("failure", "session_finished"):
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type=event_type,
                timestamp=utc_timestamp(),
                status="failed",
                failure_category=details.classification,
                failure_message=details.message,
                artifact_paths=details.artifact_paths,
            ),
        )
    die(
        details.message,
        classification=details.classification,
        artifact_paths=details.artifact_paths,
    )


def auto_resume_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
    run_configured_main: Callable[..., object],
) -> None:
    stale_locks = stale_startup_issue_locks(repository_root)
    if not stale_locks:
        return
    recovery_queue = load_startup_recovery_queue(stale_locks)
    if recovery_queue.actionable_locks:
        audit_startup_issue_locks(
            repository_root,
            observer=observer,
            stale_locks=stale_locks,
        )
    for recovery in recovery_queue.recoveries:
        run_configured_main(
            recovery.config,
            observer=observer,
            command_line_inputs=["--resume", str(recovery.manifest.path)],
        )


def run_plain_startup_recovery_if_needed(
    config: Config,
    *,
    repository_root: Path,
    observer: HarnessObserver,
    audit_startup_locks: Callable[..., object],
    auto_resume_locks: Callable[..., object],
) -> None:
    if config.runtime.resume_manifest is not None:
        return
    if config.runtime.dry_run:
        audit_startup_locks(repository_root, observer=observer)
        return
    auto_resume_locks(repository_root, observer=observer)


def _acceptance_items_from_manifest_entry(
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


def _startup_recovery_issue_file(
    recovery: StartupRecoveryEntry,
    issue_entry: object,
) -> Path:
    if isinstance(issue_entry, dict):
        for field_name in (
            "workfile_path",
            "execution_issue_file",
            "original_issue_file",
            "issue_file",
        ):
            raw_value = issue_entry.get(field_name)
            if not isinstance(raw_value, str) or not raw_value:
                continue
            issue_file = Path(raw_value)
            if not issue_file.is_absolute():
                issue_file = (recovery.manifest.artifact_dir / issue_file).resolve()
            return issue_file
    if recovery.lock.record is not None:
        return Path(recovery.lock.record.issue_file).resolve()
    return recovery.lock.lock_path.resolve()


def _startup_recovery_manifest_path(
    recovery: StartupRecoveryEntry,
    issue_entry: object,
    field_name: str,
) -> Path | None:
    if not isinstance(issue_entry, dict):
        return None
    raw_value = issue_entry.get(field_name)
    if not isinstance(raw_value, str) or not raw_value:
        return None
    path = Path(raw_value)
    if path.is_absolute():
        return path
    return (recovery.manifest.artifact_dir / path).resolve()


def startup_recovery_planned_entry(
    recovery: StartupRecoveryEntry,
    *,
    source_order: int,
) -> PlannedTaskObserverEntry:
    selected_issues = recovery.manifest.data.get("selected_issues")
    issue_entry = (
        selected_issues[0]
        if isinstance(selected_issues, list) and selected_issues
        else None
    )
    acceptance_records: tuple[AcceptanceCriterionRecord, ...] = ()
    has_persisted_acceptance_state = False
    acceptance_issue_status = None
    current_issue_cycle = None
    max_issue_cycles = None
    remaining_issue_cycles = None
    post_review_action = None
    post_review_target_cycle = None
    if isinstance(issue_entry, dict):
        acceptance_issue_status = (
            issue_entry.get("acceptance_issue_status")
            if isinstance(issue_entry.get("acceptance_issue_status"), str)
            else None
        )
        acceptance_records = manifest_acceptance_criteria_records(
            issue_entry.get("acceptance_state"),
            compatibility_items=issue_entry.get("acceptance_criteria_items"),
            issue_provider_type=(
                issue_entry.get("issue_provider_type")
                if isinstance(issue_entry.get("issue_provider_type"), str)
                else None
            ),
            issue_status=acceptance_issue_status,
        )
        has_persisted_acceptance_state = isinstance(
            issue_entry.get("acceptance_state"),
            list,
        )
        for field_name in (
            "current_issue_cycle",
            "max_issue_cycles",
            "remaining_issue_cycles",
            "post_review_target_cycle",
        ):
            raw_value = issue_entry.get(field_name)
            if field_name == "current_issue_cycle" and isinstance(raw_value, int):
                current_issue_cycle = raw_value
            if field_name == "max_issue_cycles" and isinstance(raw_value, int):
                max_issue_cycles = raw_value
            if field_name == "remaining_issue_cycles" and isinstance(raw_value, int):
                remaining_issue_cycles = raw_value
            if field_name == "post_review_target_cycle" and isinstance(raw_value, int):
                post_review_target_cycle = raw_value
        post_review_action = (
            issue_entry.get("post_review_action")
            if isinstance(issue_entry.get("post_review_action"), str)
            else None
        )
    acceptance_criteria_items = tuple(
        _acceptance_items_from_manifest_entry(issue_entry)
    )
    acceptance_completed = sum(1 for item in acceptance_criteria_items if item.checked)
    issue_heading = None
    issue_title = None
    if isinstance(issue_entry, dict):
        raw_heading = issue_entry.get("issue_heading")
        if isinstance(raw_heading, str) and raw_heading:
            issue_heading = raw_heading
        raw_title = issue_entry.get("issue_title")
        if isinstance(raw_title, str) and raw_title:
            issue_title = raw_title
    if issue_title is None and recovery.lock.record is not None:
        issue_title = recovery.lock.record.issue_title
    issue_file = _startup_recovery_issue_file(recovery, issue_entry)
    return PlannedTaskObserverEntry(
        issue_file=issue_file,
        issue_title=issue_title or issue_file.name,
        issue_heading=issue_heading,
        provider_name=(
            issue_entry.get("provider_name")
            if isinstance(issue_entry, dict)
            and isinstance(issue_entry.get("provider_name"), str)
            else None
        ),
        provider_issue_id=(
            issue_entry.get("provider_issue_id")
            if isinstance(issue_entry, dict)
            and isinstance(issue_entry.get("provider_issue_id"), str)
            else None
        ),
        provider_issue_ref=(
            issue_entry.get("provider_issue_ref")
            if isinstance(issue_entry, dict)
            and isinstance(issue_entry.get("provider_issue_ref"), str)
            else None
        ),
        source_label=(
            issue_entry.get("source_label")
            if isinstance(issue_entry, dict)
            and isinstance(issue_entry.get("source_label"), str)
            else None
        ),
        workfile_path=(
            _startup_recovery_manifest_path(recovery, issue_entry, "workfile_path")
            or _startup_recovery_manifest_path(
                recovery,
                issue_entry,
                "execution_issue_file",
            )
        ),
        status="Open",
        source_order=source_order,
        acceptance_completed=acceptance_completed,
        acceptance_total=len(acceptance_criteria_items),
        acceptance_criteria_items=acceptance_criteria_items,
        acceptance_records=acceptance_records,
        has_persisted_acceptance_state=has_persisted_acceptance_state,
        acceptance_issue_status=acceptance_issue_status,
        current_issue_cycle=current_issue_cycle,
        max_issue_cycles=max_issue_cycles,
        remaining_issue_cycles=remaining_issue_cycles,
        post_review_action=post_review_action,
        post_review_target_cycle=post_review_target_cycle,
    )


def _planned_task_identity(
    entry: PlannedTaskObserverEntry,
) -> tuple[str, str, str | None]:
    if entry.provider_issue_id:
        return (entry.provider_issue_id, entry.issue_heading or entry.issue_title, None)
    return (
        str(entry.issue_file.resolve()),
        entry.issue_heading or entry.issue_title,
        entry.issue_heading,
    )


def merge_planned_task_entries(
    prioritized: tuple[PlannedTaskObserverEntry, ...],
    incoming: tuple[PlannedTaskObserverEntry, ...],
) -> tuple[PlannedTaskObserverEntry, ...]:
    merged = list(prioritized)
    seen = {_planned_task_identity(entry) for entry in prioritized}
    for entry in incoming:
        identity = _planned_task_identity(entry)
        if identity in seen:
            continue
        merged.append(entry)
        seen.add(identity)
    return tuple(merged)


class StartupRecoveryObserver:
    def __init__(
        self,
        observer: HarnessObserver,
        recoveries: tuple[StartupRecoveryEntry, ...],
    ) -> None:
        self._observer = observer
        self._planned_entries = tuple(
            startup_recovery_planned_entry(recovery, source_order=index)
            for index, recovery in enumerate(recoveries)
        )
        self._active_index = 0

    def set_active_index(self, index: int) -> None:
        self._active_index = index

    def _remaining_planned_entries(self) -> tuple[PlannedTaskObserverEntry, ...]:
        return self._planned_entries[self._active_index :]

    def emit_remaining_snapshot(self, *, run_id: str | None) -> None:
        if not self._remaining_planned_entries():
            return
        self._observer.on_event(
            HarnessEvent(
                event_type="planned_task_snapshot_available",
                timestamp=utc_timestamp(),
                run_id=run_id,
                status="available",
                planned_tasks=self._remaining_planned_entries(),
            )
        )

    def on_event(self, event: HarnessEvent) -> None:
        if event.event_type == "planned_task_snapshot_available":
            event = replace(
                event,
                planned_tasks=merge_planned_task_entries(
                    self._remaining_planned_entries(),
                    event.planned_tasks,
                ),
            )
        self._observer.on_event(event)
