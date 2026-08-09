from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jeeves_core.core.config import ISSUE_SOURCE_POLL_SECONDS, Config
from jeeves_core.core.errors import die
from jeeves_core.core.git_refs import resolve_git_commit
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    PlannedTaskObserverEntry,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import (
    parse_implementation_report as _parse_implementation_report,
)
from jeeves_core.core.reports import (
    parse_review_report as _parse_review_report,
)
from jeeves_core.execution.acceptance_mcp import (
    start_acceptance_mcp_runtime as _start_acceptance_mcp_runtime,
)
from jeeves_core.execution.agent.types import AgentBackend
from jeeves_core.execution.contexts import (
    GitRuntimeContext,
    IssueExecutionContext,
    ObserverIssueContext,
    ObserverRuntimeContext,
    SelectedIterationContext,
    StageExecutionContext,
)
from jeeves_core.execution.finalization import (
    configured_local_issue_lifecycle,
    issue_open_acceptance_count,
)
from jeeves_core.execution.git_safety import (
    background_issue_source_paths,
    ensure_clean_worktree,
)
from jeeves_core.execution.issue_work import IssueWorkContext, local_issue_work_context
from jeeves_core.execution.iteration import (
    run_selected_iteration,
)
from jeeves_core.execution.iteration_support import (
    load_stage_issue_text,
    record_issue_failure,
)
from jeeves_core.execution.iteration_support import (
    resolve_issue_work_context as iteration_resolve_issue_work_context,
)
from jeeves_core.execution.quality_gates import (
    InterruptedRunError,
    teardown_interrupt_requested,
)
from jeeves_core.execution.quality_gates import (
    run_quality_gate_command as _run_quality_gate_command,
)
from jeeves_core.execution.resume import (
    ResumePlan,
    issue_heading_title,
    observer_issue_paths,
    stage_index_by_name,
)
from jeeves_core.execution.resume import (
    ResumeValidationError as _ResumeValidationError,
)
from jeeves_core.execution.resume import (
    git_branch_exists as _git_branch_exists,
)
from jeeves_core.execution.resume import (
    validate_resume_plan as validate_resume_plan_impl,
)
from jeeves_core.execution.stages import (
    build_stage_artifact_path as _build_stage_artifact_path,
)
from jeeves_core.execution.stages import (
    pipeline_stages,
)
from jeeves_core.execution.stages import (
    validate_stage_postconditions as _validate_stage_postconditions,
)
from jeeves_core.execution.worktree import (
    WorktreeExecution,
    cleanup_worktree_execution,
    prepare_worktree_execution,
    pushd,
    read_existing_worktree_issue_file,
)
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionRecord,
    acceptance_origin_for_provider_type,
    active_acceptance_criteria_items,
    bootstrap_acceptance_criteria_records,
    manifest_acceptance_criteria_records,
)
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
)
from jeeves_core.issues.local_provider import issue_source_description
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockLease,
    IssueLockManager,
    IssueLockOwner,
)
from jeeves_core.issues.models import (
    IssueClaimResult,
    IssueLifecycle,
    IssueLifecycleError,
    IssueSection,
    IssueSelection,
    PlannedIssueEntry,
)
from jeeves_core.issues.parsing import (
    find_issue_section_by_heading_in_text,
    is_actionable_issue_section,
    parse_issue_text,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError
from jeeves_core.providers.selection import (
    find_next_issue_for_planning,
    find_next_issue_with_lock,
    planned_issue_snapshot,
)

ResumeValidationError = _ResumeValidationError
build_stage_artifact_path = _build_stage_artifact_path
run_quality_gate_command = _run_quality_gate_command
validate_stage_postconditions = _validate_stage_postconditions
parse_implementation_report = _parse_implementation_report
parse_review_report = _parse_review_report
start_acceptance_mcp_runtime = _start_acceptance_mcp_runtime
git_branch_exists = _git_branch_exists


def _sync_runtime_facade_dependencies() -> None:
    import jeeves_core.execution.iteration as iteration_module
    import jeeves_core.execution.quality_gates as quality_gates_module
    import jeeves_core.execution.resume as resume_module
    import jeeves_core.execution.stages as stages_module

    iteration_module.pipeline_stages = pipeline_stages
    iteration_module.start_acceptance_mcp_runtime = start_acceptance_mcp_runtime
    iteration_module.validate_stage_postconditions = validate_stage_postconditions
    quality_gates_module.run_quality_gate_command = run_quality_gate_command
    resume_module.git_branch_exists = git_branch_exists
    stages_module.parse_implementation_report = parse_implementation_report
    stages_module.parse_review_report = parse_review_report


def current_git_branch(cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return result.stdout.strip()


def current_git_commit(cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return result.stdout.strip()


def current_git_repository_root(cwd: Path | None = None) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return Path(result.stdout.strip()).resolve()


def issue_lock_manager(repository_root: Path) -> IssueLockManager:
    return IssueLockManager(repository_root / ".jeeves-locks")


def issue_lock_owner(manifest: RunManifest) -> IssueLockOwner:
    return IssueLockOwner.for_run(
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )


PLANNED_TASK_PREVIEW_LIMIT: int | None = None
LARGE_NO_PLANNING_ACCEPTANCE_THRESHOLD = 8
LARGE_NO_PLANNING_TEXT_THRESHOLD = 4000
LARGE_NO_PLANNING_COMBINED_ACCEPTANCE_THRESHOLD = 5
LARGE_NO_PLANNING_COMBINED_TEXT_THRESHOLD = 2000


@dataclass(frozen=True)
class LargeNoPlanningRisk:
    issue_file: Path
    issue_title: str
    acceptance_count: int
    issue_text_chars: int
    warning_message: str


def _large_no_planning_warning(
    *, issue_title: str, acceptance_count: int, issue_text_chars: int
) -> str:
    return (
        "refusing risky --no-planning run for "
        f"{issue_title!r}: issue has {acceptance_count} acceptance criteria and "
        f"{issue_text_chars} characters. Re-run with planning enabled (remove "
        "--no-planning) so Jeeves can split the work, or pass "
        "--allow-large-no-planning if you intentionally accept one large "
        "implementation conversation."
    )


def _issue_is_risky_without_planning(issue_text: str) -> tuple[bool, int, int]:
    parsed_issue = parse_issue_text(issue_text)
    acceptance_count = parsed_issue.acceptance_total_count
    issue_text_chars = len(issue_text)
    too_many_acceptance_items = (
        acceptance_count >= LARGE_NO_PLANNING_ACCEPTANCE_THRESHOLD
    )
    too_large_overall = issue_text_chars >= LARGE_NO_PLANNING_TEXT_THRESHOLD
    combined_risk = (
        acceptance_count >= LARGE_NO_PLANNING_COMBINED_ACCEPTANCE_THRESHOLD
        and issue_text_chars >= LARGE_NO_PLANNING_COMBINED_TEXT_THRESHOLD
    )
    return (
        too_many_acceptance_items or too_large_overall or combined_risk,
        acceptance_count,
        issue_text_chars,
    )


def preview_large_no_planning_risk(
    config: Config,
    *,
    repository_root: Path,
    manifest: RunManifest | None = None,
) -> LargeNoPlanningRisk | None:
    if (
        config.runtime.planning_enabled
        or config.runtime.allow_large_no_planning
        or config.runtime.resume_manifest is not None
        or manifest is not None
    ):
        return None
    try:
        selection = find_next_issue_for_planning(
            config.issue_source,
            lock_manager=issue_lock_manager(repository_root),
            include_issue=worktree_issue_actionable_filter(
                config=config,
                repository_root=repository_root,
                manifest=manifest,
            ),
        )
    except ActionableIssueLocksError:
        return None
    if selection is None:
        return None
    is_risky, acceptance_count, issue_text_chars = _issue_is_risky_without_planning(
        selection.text
    )
    if not is_risky:
        return None
    parsed_issue = parse_issue_text(selection.text)
    return LargeNoPlanningRisk(
        issue_file=selection.issue_file,
        issue_title=parsed_issue.display_title,
        acceptance_count=acceptance_count,
        issue_text_chars=issue_text_chars,
        warning_message=_large_no_planning_warning(
            issue_title=parsed_issue.display_title,
            acceptance_count=acceptance_count,
            issue_text_chars=issue_text_chars,
        ),
    )


def emit_planned_snapshot_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    snapshot: tuple[PlannedIssueEntry, ...],
) -> None:
    planned_tasks = planned_task_observer_entries(snapshot, manifest=manifest)
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="planned_task_snapshot_available",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="available",
            artifact_paths=(manifest.path, manifest.timeline_path),
            planned_tasks=tuple(planned_tasks),
        ),
    )


def current_planned_snapshot(
    *,
    config: Config,
    lock_manager: IssueLockManager,
    lock_owner: IssueLockOwner,
    repository_root: Path,
    manifest: RunManifest | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    return planned_issue_snapshot(
        config.issue_source,
        limit=PLANNED_TASK_PREVIEW_LIMIT,
        lock_manager=lock_manager,
        owner=lock_owner,
        include_issue=worktree_issue_actionable_filter(
            config=config,
            repository_root=repository_root,
            manifest=manifest,
        ),
    )


def worktree_issue_actionable_filter(
    *, config: Config, repository_root: Path, manifest: RunManifest | None = None
) -> Callable[[Path, IssueSection], bool] | None:
    if config.runtime.worktree.root_dir is None and manifest is None:
        return None

    def include_issue(issue_file: Path, section: IssueSection) -> bool:
        if manifest is not None and _manifest_completed_selected_issue(
            manifest, issue_file, section
        ):
            return False
        if config.runtime.worktree.root_dir is None:
            return True
        worktree_text = read_existing_worktree_issue_file(
            worktree_config=config.runtime.worktree,
            repository_root=repository_root,
            issue_file=issue_file,
            issue_heading=section.title,
        )
        if worktree_text is None:
            return True
        worktree_section = find_issue_section_by_heading_in_text(
            worktree_text, section.title
        )
        if worktree_section is None:
            return True
        return is_actionable_issue_section(worktree_section)

    return include_issue


def _manifest_completed_selected_issue(
    manifest: RunManifest, issue_file: Path, section: IssueSection
) -> bool:
    for issue_index, issue_entry in enumerate(manifest.selected_issues):
        if not _manifest_issue_matches_section(
            manifest, issue_entry, issue_file, section
        ):
            continue
        current_state = issue_entry.get("current_state")
        if current_state in {"commit_done", "review_skipped"}:
            return True
        if current_state == "review_done":
            return (
                manifest.issue_post_review_action(issue_index) is None
                and not manifest.issue_implementation_changed_files(issue_index)
                and issue_open_acceptance_count(manifest, issue_index) == 0
            )
    return False


def _manifest_issue_matches_section(
    manifest: RunManifest,
    issue_entry: dict[str, object],
    issue_file: Path,
    section: IssueSection,
) -> bool:
    try:
        if issue_entry.get("issue_id") == issue_identity_key(
            issue_file,
            section.display_title,
        ):
            return True
    except OSError:
        pass

    issue_heading = issue_entry.get("issue_heading")
    issue_title = issue_entry.get("issue_title")
    if issue_heading != section.title and issue_title != section.display_title:
        return False
    issue_paths = set(_manifest_issue_path_candidates(manifest, issue_entry))
    return issue_file.resolve() in issue_paths


def find_next_issue_for_execution(
    config: Config,
    *,
    lock_manager: IssueLockManager,
    lock_owner: IssueLockOwner,
    repository_root: Path,
    manifest: RunManifest | None = None,
) -> IssueSelection | None:
    return find_next_issue_with_lock(
        config.issue_source,
        lock_manager=lock_manager,
        owner=lock_owner,
        include_issue=worktree_issue_actionable_filter(
            config=config,
            repository_root=repository_root,
            manifest=manifest,
        ),
    )


def claim_issue_for_execution(
    selection: IssueSelection,
) -> IssueClaimResult:
    return selection.lifecycle.claim()


def planned_task_observer_entries(
    snapshot: tuple[PlannedIssueEntry, ...],
    *,
    manifest: RunManifest | None = None,
) -> tuple[PlannedTaskObserverEntry, ...]:
    planned_tasks: list[PlannedTaskObserverEntry] = []
    for entry in snapshot:
        manifest_issue_entry = _manifest_issue_entry_for_planned_task(manifest, entry)
        acceptance_issue_status: str | None = None
        acceptance_records: tuple[AcceptanceCriterionRecord, ...] = ()
        has_persisted_acceptance_state = False
        current_issue_cycle = None
        max_issue_cycles = None
        remaining_issue_cycles = None
        post_review_action = None
        post_review_target_cycle = None
        parent_issue_id = None
        parent_issue_title = None
        atomic_task_id = None
        atomic_task_title = None
        acceptance_items = entry.acceptance_criteria.items
        acceptance_completed = entry.acceptance_criteria.completed_count
        acceptance_total = entry.acceptance_criteria.total_count
        if isinstance(manifest_issue_entry, dict):
            manifest_task_entry = _manifest_current_atomic_task_entry(
                manifest_issue_entry
            )
            manifest_acceptance_entry = manifest_task_entry or manifest_issue_entry
            group_entry = manifest_issue_entry.get("issue_group")
            if isinstance(group_entry, dict):
                parent_issue_id = cast(
                    str | None,
                    group_entry.get("parent_issue_id")
                    if isinstance(group_entry.get("parent_issue_id"), str)
                    else None,
                )
                parent_issue_title = cast(
                    str | None,
                    group_entry.get("parent_issue_title")
                    if isinstance(group_entry.get("parent_issue_title"), str)
                    else None,
                )
            if isinstance(manifest_task_entry, dict):
                atomic_task_id = cast(
                    str | None,
                    manifest_task_entry.get("atomic_task_id")
                    if isinstance(manifest_task_entry.get("atomic_task_id"), str)
                    else None,
                )
                atomic_task_title = cast(
                    str | None,
                    manifest_task_entry.get("issue_title")
                    if isinstance(manifest_task_entry.get("issue_title"), str)
                    else None,
                )
            raw_acceptance_issue_status = manifest_acceptance_entry.get(
                "acceptance_issue_status"
            )
            acceptance_issue_status = (
                cast(str, raw_acceptance_issue_status)
                if isinstance(raw_acceptance_issue_status, str)
                else None
            )
            acceptance_records = manifest_acceptance_criteria_records(
                manifest_acceptance_entry.get("acceptance_state"),
                compatibility_items=manifest_acceptance_entry.get(
                    "acceptance_criteria_items"
                ),
                issue_provider_type=(
                    cast(str, manifest_issue_entry.get("issue_provider_type"))
                    if isinstance(manifest_issue_entry.get("issue_provider_type"), str)
                    else None
                ),
                issue_status=acceptance_issue_status,
            )
            has_persisted_acceptance_state = isinstance(
                manifest_acceptance_entry.get("acceptance_state"), list
            )
            if has_persisted_acceptance_state or acceptance_records:
                acceptance_items = active_acceptance_criteria_items(acceptance_records)
                acceptance_completed = sum(
                    1 for item in acceptance_items if item.checked
                )
                acceptance_total = len(acceptance_items)
            current_issue_cycle = _manifest_issue_int(
                manifest_acceptance_entry, "current_issue_cycle"
            )
            max_issue_cycles = _manifest_issue_int(
                manifest_acceptance_entry, "max_issue_cycles"
            )
            remaining_issue_cycles = _manifest_issue_int(
                manifest_acceptance_entry, "remaining_issue_cycles"
            )
            post_review_action = (
                cast(str, manifest_acceptance_entry.get("post_review_action"))
                if isinstance(manifest_acceptance_entry.get("post_review_action"), str)
                else None
            )
            post_review_target_cycle = _manifest_issue_int(
                manifest_acceptance_entry, "post_review_target_cycle"
            )
        planned_tasks.append(
            PlannedTaskObserverEntry(
                issue_file=entry.issue_file,
                issue_title=entry.display_title,
                issue_heading=entry.heading,
                provider_name=getattr(entry, "provider_name", None),
                provider_issue_id=getattr(entry, "provider_issue_id", None),
                provider_issue_ref=getattr(entry, "provider_issue_ref", None),
                source_label=getattr(entry, "source_label", None),
                workfile_path=getattr(entry, "workfile_path", None),
                status=entry.status,
                source_order=entry.source_order,
                acceptance_completed=acceptance_completed,
                acceptance_total=acceptance_total,
                acceptance_criteria_items=acceptance_items,
                acceptance_records=acceptance_records,
                has_persisted_acceptance_state=has_persisted_acceptance_state,
                acceptance_issue_status=acceptance_issue_status,
                current_issue_cycle=current_issue_cycle,
                max_issue_cycles=max_issue_cycles,
                remaining_issue_cycles=remaining_issue_cycles,
                post_review_action=post_review_action,
                post_review_target_cycle=post_review_target_cycle,
                parent_issue_id=parent_issue_id,
                parent_issue_title=parent_issue_title,
                atomic_task_id=atomic_task_id,
                atomic_task_title=atomic_task_title,
            )
        )
    return tuple(planned_tasks)


def _manifest_current_atomic_task_entry(
    issue_entry: dict[str, object]
) -> dict[str, object] | None:
    group_entry = issue_entry.get("issue_group")
    if not isinstance(group_entry, dict):
        return None
    current_atomic_task_id = group_entry.get("current_atomic_task_id")
    atomic_tasks = group_entry.get("atomic_tasks")
    if not isinstance(atomic_tasks, list):
        return None
    for task_entry in atomic_tasks:
        if not isinstance(task_entry, dict):
            continue
        if task_entry.get("atomic_task_id") == current_atomic_task_id:
            return task_entry
    return None


def _manifest_issue_int(issue_entry: dict[str, object], field_name: str) -> int | None:
    value = issue_entry.get(field_name)
    return value if isinstance(value, int) else None


def _manifest_issue_path_candidates(
    manifest: RunManifest, issue_entry: dict[str, object]
) -> tuple[Path, ...]:
    artifact_dir = manifest.path.parent
    paths: list[Path] = []
    seen: set[Path] = set()
    for field_name in (
        "workfile_path",
        "original_issue_file",
        "issue_file",
        "execution_issue_file",
    ):
        raw_value = issue_entry.get(field_name)
        if not isinstance(raw_value, str) or not raw_value:
            continue
        path = Path(raw_value)
        resolved = path if path.is_absolute() else (artifact_dir / path).resolve()
        if resolved in seen:
            continue
        paths.append(resolved)
        seen.add(resolved)
    return tuple(paths)


def _manifest_issue_entry_for_planned_task(
    manifest: RunManifest | None, entry: PlannedIssueEntry
) -> dict[str, object] | None:
    if manifest is None:
        return None
    selected_issues = manifest.data.get("selected_issues")
    if not isinstance(selected_issues, list):
        return None
    entry_paths = {
        path.resolve()
        for path in (entry.issue_file, entry.workfile_path)
        if path is not None
    }
    for issue_entry in selected_issues:
        if not isinstance(issue_entry, dict):
            continue
        provider_issue_id = issue_entry.get("provider_issue_id")
        if (
            entry.provider_issue_id is not None
            and isinstance(provider_issue_id, str)
            and provider_issue_id == entry.provider_issue_id
        ):
            return issue_entry
        issue_heading = issue_entry.get("issue_heading")
        if isinstance(issue_heading, str) and issue_heading == entry.heading:
            issue_paths = set(_manifest_issue_path_candidates(manifest, issue_entry))
            if not entry_paths or entry_paths & issue_paths:
                return issue_entry
        issue_title = issue_entry.get("issue_title")
        if isinstance(issue_title, str) and issue_title == entry.display_title:
            issue_paths = set(_manifest_issue_path_candidates(manifest, issue_entry))
            if not entry_paths or entry_paths & issue_paths:
                return issue_entry
    return None


def emit_session_waiting_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    message: str,
    waiting_reason: str,
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="session_waiting",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="waiting",
            failure_category=waiting_reason,
            message=message,
            artifact_paths=(manifest.path, manifest.timeline_path),
        ),
    )


def issue_source_poll_error_message(config: Config, error: ProviderHttpError) -> str:
    provider_description = issue_source_description(config.issue_source)
    detail = provider_request_error_message(config, error)
    return f"jeeves: waiting for actionable issues in {provider_description} ({detail})"


def provider_request_error_message(config: Config, error: ProviderHttpError) -> str:
    if config.issue_source.github is not None:
        from jeeves_core.providers.github import github_provider_error_message

        return github_provider_error_message(error)
    elif config.issue_source.forgejo is not None:
        from jeeves_core.providers.forgejo import forgejo_provider_error_message

        return forgejo_provider_error_message(error)
    elif config.issue_source.jira is not None:
        from jeeves_core.providers.jira import jira_provider_error_message

        return jira_provider_error_message(error)
    return error.message


def wait_for_issue_source_poll(
    *,
    poll_seconds: float = ISSUE_SOURCE_POLL_SECONDS,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
) -> None:
    if teardown_interrupt_requested(interruption_is_teardown_caused):
        raise InterruptedRunError(teardown_caused=True)
    try:
        time.sleep(poll_seconds)
    except KeyboardInterrupt as exc:
        raise InterruptedRunError(
            teardown_caused=teardown_interrupt_requested(
                interruption_is_teardown_caused
            )
        ) from exc
    if teardown_interrupt_requested(interruption_is_teardown_caused):
        raise InterruptedRunError(teardown_caused=True)


def emit_failure_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    iteration_number: int | None,
    issue_file: Path | None,
    issue_work_context: IssueWorkContext | None,
    issue_title: str | None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    stage_name: str | None,
    classification: str | None,
    message: str,
    artifact_paths: tuple[Path, ...] = (),
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="failure",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=issue_work_context,
            issue_title=issue_title,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path,
            stage_name=stage_name,
            status="failed",
            failure_category=classification,
            failure_message=message,
            artifact_paths=(manifest.path, manifest.timeline_path, *artifact_paths),
        ),
    )


def emit_interruption_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    iteration_number: int | None,
    issue_file: Path | None,
    issue_work_context: IssueWorkContext | None,
    issue_title: str | None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    stage_name: str | None,
    message: str,
    artifact_paths: tuple[Path, ...] = (),
) -> None:
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="interruption",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            issue_file=issue_file,
            issue_work_context=issue_work_context,
            issue_title=issue_title,
            provider_name=provider_name,
            provider_issue_id=provider_issue_id,
            provider_issue_ref=provider_issue_ref,
            source_label=source_label,
            workfile_path=workfile_path,
            stage_name=stage_name,
            status="interrupted",
            failure_category="interrupted",
            failure_message=message,
            artifact_paths=(manifest.path, manifest.timeline_path, *artifact_paths),
        ),
    )


def current_git_context(cwd: Path | None = None) -> tuple[str, str]:
    return cast(str, _invoke_git_reader(current_git_branch, cwd)), cast(
        str, _invoke_git_reader(current_git_commit, cwd)
    )


def read_current_git_context(cwd: Path | None = None) -> tuple[str, str]:
    if cwd is None:
        return current_git_context()
    try:
        return current_git_context(cwd)
    except TypeError:
        return current_git_context()


def _invoke_git_reader(
    reader: Callable[..., str | Path], cwd: Path | None
) -> str | Path:
    if cwd is None:
        return reader()
    try:
        return reader(cwd)
    except TypeError:
        return reader()


def resolve_repository_commit(repository_root: Path, commit: str) -> str | None:
    return resolve_git_commit(repository_root, commit)


def build_git_runtime() -> GitRuntimeContext:
    return GitRuntimeContext(
        read_current_context=read_current_git_context,
        resolve_repository_commit=resolve_repository_commit,
        current_branch=current_git_branch,
        current_commit=current_git_commit,
        current_repository_root=current_git_repository_root,
        invoke_reader=_invoke_git_reader,
    )


def build_observer_issue_context(
    *,
    manifest: RunManifest,
    issue_index: int,
    issue_file: Path,
    issue_work_context: IssueWorkContext,
    issue_title: str,
    issue_heading: str,
) -> ObserverIssueContext:
    issue_entry = manifest.selected_issues[issue_index]
    provider_name = issue_entry.get("provider_name")
    provider_issue_id = issue_entry.get("provider_issue_id")
    provider_issue_ref = issue_entry.get("provider_issue_ref")
    source_label = issue_entry.get("source_label")
    original_issue_file, execution_issue_file = observer_issue_paths(
        manifest, issue_index, issue_file
    )
    workfile_value = issue_entry.get("workfile_path")
    workfile_path = None
    if isinstance(workfile_value, str) and workfile_value:
        workfile_candidate = Path(workfile_value)
        workfile_path = (
            workfile_candidate
            if workfile_candidate.is_absolute()
            else manifest.artifact_dir / workfile_candidate
        )
    return ObserverIssueContext(
        issue_file=issue_file,
        issue_work_context=issue_work_context,
        issue_title=issue_title,
        issue_heading=issue_heading,
        original_issue_file=original_issue_file,
        execution_issue_file=execution_issue_file,
        provider_name=provider_name if isinstance(provider_name, str) else None,
        provider_issue_id=(
            provider_issue_id if isinstance(provider_issue_id, str) else None
        ),
        provider_issue_ref=(
            provider_issue_ref if isinstance(provider_issue_ref, str) else None
        ),
        source_label=source_label if isinstance(source_label, str) else None,
        workfile_path=workfile_path,
    )


def resolve_issue_work_context(
    work_context: IssueWorkContext, execution: WorktreeExecution
) -> tuple[IssueWorkContext, Path | None]:
    return iteration_resolve_issue_work_context(work_context, execution)


def validate_resume_plan(
    config: Config,
    manifest: RunManifest,
    *,
    sync_issue_file: bool = True,
) -> ResumePlan:
    _sync_runtime_facade_dependencies()
    git_runtime = build_git_runtime()
    return validate_resume_plan_impl(
        config,
        manifest,
        git_runtime=git_runtime,
        record_issue_failure=record_issue_failure,
        sync_issue_file=sync_issue_file,
    )


def run_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_text: str,
    manifest: RunManifest | None = None,
    issue_lock: IssueLockLease | None = None,
    issue_ref: IssueProviderRef | None = None,
    source_url: str | None = None,
    provider_name: str | None = None,
    provider_issue_id: str | None = None,
    provider_issue_ref: str | None = None,
    source_label: str | None = None,
    workfile_path: Path | None = None,
    observer: HarnessObserver | None = None,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    work_context: IssueWorkContext | None = None,
    issue_work_context: IssueWorkContext | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> bool:
    _sync_runtime_facade_dependencies()
    git_runtime = build_git_runtime()
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    if manifest is None:
        manifest = RunManifest(
            tmp_dir,
            cwd=Path.cwd(),
            execution_cwd=Path.cwd(),
            command_line_inputs=[],
            repository_root=Path.cwd(),
        )
    selected_issue_work_context = issue_work_context or work_context
    if selected_issue_work_context is None:
        selected_issue_work_context = local_issue_work_context(issue_file)
    if selected_issue_work_context.selected_issue_text is not None:
        issue_text = selected_issue_work_context.selected_issue_text
    if issue_ref is None and isinstance(
        selected_issue_work_context.source_ref, IssueProviderRef
    ):
        issue_ref = selected_issue_work_context.source_ref
    if issue_ref is not None:
        provider_name = provider_name or issue_ref.provider_name
        provider_issue_id = provider_issue_id or issue_ref.stable_key
        provider_issue_ref = provider_issue_ref or issue_ref.display_ref
        source_label = source_label or issue_ref.display_ref
    issue_heading, selected_issue_title = issue_heading_title(issue_text)
    lifecycle = issue_lifecycle or IssueLifecycle()
    try:
        issue_file.resolve().relative_to(manifest.repository_root.resolve())
        enforce_git_safety = True
    except ValueError:
        enforce_git_safety = False
    if enforce_git_safety:
        selected_issue_paths = tuple(
            str(path)
            for path in (
                issue_file,
                selected_issue_work_context.source_issue_file,
                selected_issue_work_context.editable_workfile,
                selected_issue_work_context.workfile_path,
            )
            if path is not None
        )
        base_git_state = ensure_clean_worktree(
            manifest.repository_root,
            manifest.cwd,
            when="before task start",
            allowed_dirty_paths=(
                *selected_issue_paths,
                *background_issue_source_paths(
                    config.issue_source,
                    repository_root=manifest.repository_root,
                    cwd=manifest.cwd,
                    selected_paths=selected_issue_paths,
                ),
            ),
        )
    else:
        base_git_state = None
    try:
        claim_result = claim_issue_for_execution(
            IssueSelection(issue_file=issue_file, text=issue_text, lifecycle=lifecycle)
        )
    except IssueLifecycleError as error:
        log.line(
            "Provider claim failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            error.message,
            classification=error.classification,
            issue_title=selected_issue_title,
            stage="selection",
        )
    if claim_result.status != "claimed":
        log.line(
            "Provider claim skipped issue: "
            f"issue_title={selected_issue_title!r} reason={claim_result.reason!r}"
        )
        if issue_lock is not None:
            issue_lock_manager(manifest.repository_root).release(issue_lock)
        return False
    worktree_execution = prepare_worktree_execution(
        worktree_config=config.runtime.worktree,
        original_cwd=manifest.cwd,
        repository_root=manifest.repository_root,
        issue_heading=issue_heading,
        base_ref=(
            cast(
                str,
                git_runtime.invoke_reader(git_runtime.current_commit, manifest.cwd),
            )
            if config.runtime.worktree.root_dir is not None
            else ""
        ),
    )
    (
        selected_issue_work_context,
        recorded_original_issue_file,
    ) = iteration_resolve_issue_work_context(
        selected_issue_work_context, worktree_execution
    )
    issue_file = selected_issue_work_context.editable_workfile
    if issue_lifecycle is None:
        lifecycle = configured_local_issue_lifecycle(
            config,
            issue_file=issue_file,
            issue_heading=issue_heading,
        )
    if provider_name is not None and workfile_path is None:
        workfile_path = selected_issue_work_context.workfile_path
    if (
        selected_issue_work_context.mode == "remote"
        and selected_issue_work_context.selected_issue_text is not None
    ):
        selected_issue_work_context.editable_workfile.parent.mkdir(
            parents=True, exist_ok=True
        )
        selected_issue_work_context.editable_workfile.write_text(
            selected_issue_work_context.selected_issue_text,
            encoding="utf-8",
        )
    manifest.record_execution_context(
        execution_cwd=worktree_execution.execution_cwd,
        worktree_path=worktree_execution.worktree_path,
        worktree_branch=worktree_execution.branch,
        worktree_cleanup=worktree_execution.cleanup,
    )
    if enforce_git_safety:
        ensure_clean_worktree(
            manifest.repository_root,
            worktree_execution.execution_cwd,
            when="before implementation start",
            allowed_dirty_paths=(
                *selected_issue_paths,
                *background_issue_source_paths(
                    config.issue_source,
                    repository_root=manifest.repository_root,
                    cwd=worktree_execution.execution_cwd,
                    selected_paths=selected_issue_paths,
                ),
            ),
        )
    selected_branch = cast(
        str,
        git_runtime.invoke_reader(
            git_runtime.current_branch, worktree_execution.execution_cwd
        ),
    )
    selected_commit = cast(
        str,
        git_runtime.invoke_reader(
            git_runtime.current_commit, worktree_execution.execution_cwd
        ),
    )
    parsed_issue = parse_issue_text(issue_text)
    acceptance_records = bootstrap_acceptance_criteria_records(
        parsed_issue.acceptance_criteria_items,
        origin=acceptance_origin_for_provider_type(
            selected_issue_work_context.provider_type
        ),
        issue_status=parsed_issue.status,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        original_issue_file=recorded_original_issue_file,
        issue_provider_type=selected_issue_work_context.provider_type,
        issue_source_ref=selected_issue_work_context.source_display_ref,
        issue_title=selected_issue_title,
        issue_ref=issue_ref,
        source_url=source_url,
        issue_heading=issue_heading,
        provider_name=provider_name,
        provider_issue_id=provider_issue_id,
        provider_issue_ref=provider_issue_ref,
        source_label=source_label,
        workfile_path=workfile_path or issue_file,
        iteration_number=iteration_number,
        initial_state="selected",
        selected_branch=selected_branch,
        selected_commit=selected_commit,
        git_safety_enforced=enforce_git_safety,
        base_branch=(
            base_git_state.branch if base_git_state is not None else selected_branch
        )
        or selected_branch,
        base_commit=(
            base_git_state.commit if base_git_state is not None else selected_commit
        )
        or selected_commit,
        base_worktree_status=(
            base_git_state.status_entries if base_git_state is not None else ()
        ),
        max_issue_cycles=config.runtime.max_issue_cycles,
        issue_lock=issue_lock,
        worktree_branch=worktree_execution.branch,
        worktree_path=worktree_execution.worktree_path,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_records=acceptance_records,
        acceptance_issue_status=parsed_issue.status,
    )
    observer_issue = build_observer_issue_context(
        manifest=manifest,
        issue_index=issue_index,
        issue_file=issue_file,
        issue_work_context=selected_issue_work_context,
        issue_title=selected_issue_title,
        issue_heading=issue_heading,
    )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="issue_selected",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            iteration_number=iteration_number,
            **observer_issue.event_kwargs(),
            status="selected",
            artifact_paths=(manifest.path, manifest.timeline_path),
        ),
    )
    iteration_completed = False
    stage_issue = IssueExecutionContext(
        iteration_number=iteration_number,
        manifest=manifest,
        issue_index=issue_index,
        issue=observer_issue,
    )
    runtime = ObserverRuntimeContext(
        observer=observer,
        interruption_is_teardown_caused=interruption_is_teardown_caused,
        emit_failure_event=emit_failure_event,
        emit_interruption_event=emit_interruption_event,
    )
    with pushd(worktree_execution.execution_cwd):
        try:
            run_selected_iteration(
                context=SelectedIterationContext(
                    stage=StageExecutionContext(
                        config=config,
                        log=log,
                        tmp_dir=tmp_dir,
                        backend=backend,
                        issue=stage_issue,
                        git=git_runtime,
                        runtime=runtime,
                    ),
                    issue_text=(
                    issue_text
                    if issue_file == selected_issue_work_context.source_issue_file
                    else load_stage_issue_text(
                        pipeline_stages()[0], selected_issue_work_context, issue_heading
                    )
                    ),
                    start_stage_index=0,
                    state_before_resume=None,
                    issue_lifecycle=lifecycle,
                    post_review_action=None,
                    post_review_target_cycle=None,
                    provider_request_error_message=provider_request_error_message,
                    stage_index_by_name=stage_index_by_name,
                )
            )
            iteration_completed = True
        finally:
            if iteration_completed:
                if issue_lock is not None:
                    issue_lock_manager(manifest.repository_root).release(issue_lock)
                cleanup_worktree_execution(worktree_execution)
    return True


def resume_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    manifest: RunManifest,
    observer: HarnessObserver | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> None:
    _sync_runtime_facade_dependencies()
    git_runtime = build_git_runtime()
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    plan = validate_resume_plan(config, manifest)
    observer_issue = build_observer_issue_context(
        manifest=manifest,
        issue_index=plan.issue_index,
        issue_file=plan.issue_file,
        issue_work_context=plan.issue_work_context,
        issue_title=plan.issue_title,
        issue_heading=plan.issue_heading,
    )
    run_selected_iteration(
        context=SelectedIterationContext(
            stage=StageExecutionContext(
                config=config,
                log=log,
                tmp_dir=tmp_dir,
                backend=backend,
                issue=IssueExecutionContext(
                    iteration_number=plan.iteration_number,
                    manifest=manifest,
                    issue_index=plan.issue_index,
                    issue=observer_issue,
                ),
                git=git_runtime,
                runtime=ObserverRuntimeContext(
                    observer=observer,
                    emit_failure_event=emit_failure_event,
                    emit_interruption_event=emit_interruption_event,
                ),
            ),
            issue_text=plan.issue_text,
            start_stage_index=plan.start_stage_index,
            state_before_resume=plan.resume_state,
            issue_lifecycle=(
                plan.issue_lifecycle if issue_lifecycle is None else issue_lifecycle
            ),
            post_review_action=plan.post_review_action,
            post_review_target_cycle=plan.post_review_target_cycle,
            provider_request_error_message=provider_request_error_message,
            stage_index_by_name=stage_index_by_name,
        )
    )


def run_loop(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    manifest: RunManifest | None = None,
    resume_plan: ResumePlan | None = None,
    observer: HarnessObserver | None = None,
    interruption_is_teardown_caused: Callable[[], bool] | None = None,
    issue_lifecycle: IssueLifecycle | None = None,
) -> int:
    _sync_runtime_facade_dependencies()
    git_runtime = build_git_runtime()
    observer = cast(
        HarnessObserver,
        observer or getattr(backend, "observer", NO_OP_HARNESS_OBSERVER),
    )
    if manifest is None:
        manifest = RunManifest(
            tmp_dir,
            cwd=Path.cwd(),
            execution_cwd=Path.cwd(),
            command_line_inputs=[],
        )
    completed = manifest.completed_iterations
    lock_manager = issue_lock_manager(manifest.repository_root)
    lock_owner = issue_lock_owner(manifest)
    try:
        planned_snapshot = current_planned_snapshot(
            config=config,
            lock_manager=lock_manager,
            lock_owner=lock_owner,
            repository_root=manifest.repository_root,
            manifest=manifest,
        )
    except ProviderHttpError as error:
        planned_snapshot = ()
        waiting_message = issue_source_poll_error_message(config, error)
        print(waiting_message, file=sys.stderr)
        emit_session_waiting_event(
            observer=observer,
            manifest=manifest,
            message=waiting_message,
            waiting_reason=error.classification,
        )
    emit_planned_snapshot_event(
        observer=observer,
        manifest=manifest,
        snapshot=planned_snapshot,
    )

    if resume_plan is not None:
        resume_lock: IssueLockLease
        try:
            resume_lock = lock_manager.acquire(
                issue_file=resume_plan.issue_file,
                issue_title=resume_plan.issue_title,
                owner=lock_owner,
                issue_ref=resume_plan.issue_ref,
                source_url=resume_plan.source_url,
            )
        except IssueLockConflict as error:
            die(
                error.reason,
                classification="issue_locked",
                artifact_paths=(error.lock_path,),
            )
        resumed_completed = False
        try:
            with pushd(manifest.execution_cwd):
                observer_issue = build_observer_issue_context(
                    manifest=manifest,
                    issue_index=resume_plan.issue_index,
                    issue_file=resume_plan.issue_file,
                    issue_work_context=resume_plan.issue_work_context,
                    issue_title=resume_plan.issue_title,
                    issue_heading=resume_plan.issue_heading,
                )
                run_selected_iteration(
                    context=SelectedIterationContext(
                        stage=StageExecutionContext(
                            config=config,
                            log=log,
                            tmp_dir=tmp_dir,
                            backend=backend,
                            issue=IssueExecutionContext(
                                iteration_number=resume_plan.iteration_number,
                                manifest=manifest,
                                issue_index=resume_plan.issue_index,
                                issue=observer_issue,
                            ),
                            git=git_runtime,
                            runtime=ObserverRuntimeContext(
                                observer=observer,
                                interruption_is_teardown_caused=(
                                    interruption_is_teardown_caused
                                ),
                                emit_failure_event=emit_failure_event,
                                emit_interruption_event=emit_interruption_event,
                            ),
                        ),
                        issue_text=resume_plan.issue_text,
                        start_stage_index=resume_plan.start_stage_index,
                        state_before_resume=resume_plan.resume_state,
                        issue_lifecycle=(
                            resume_plan.issue_lifecycle
                            if issue_lifecycle is None
                            else issue_lifecycle
                        ),
                        post_review_action=resume_plan.post_review_action,
                        post_review_target_cycle=resume_plan.post_review_target_cycle,
                        provider_request_error_message=provider_request_error_message,
                        stage_index_by_name=stage_index_by_name,
                    )
                )
            resumed_completed = True
        finally:
            if resumed_completed:
                lock_manager.release(resume_lock)
        completed += 1
        manifest.record_completed_iterations(completed)

    idle_message: str | None = None
    while True:
        if config.iterations is not None and completed >= config.iterations:
            waiting_reason = "iteration_limit_reached"
            waiting_message = "jeeves: waiting after completing configured iterations"
            if waiting_message != idle_message:
                print(waiting_message, file=sys.stderr)
                emit_session_waiting_event(
                    observer=observer,
                    manifest=manifest,
                    message=waiting_message,
                    waiting_reason=waiting_reason,
                )
                idle_message = waiting_message
            wait_for_issue_source_poll(
                interruption_is_teardown_caused=interruption_is_teardown_caused,
            )
            continue

        snapshot_failed = False
        try:
            latest_snapshot = current_planned_snapshot(
                config=config,
                lock_manager=lock_manager,
                lock_owner=lock_owner,
                repository_root=manifest.repository_root,
                manifest=manifest,
            )
        except ProviderHttpError as error:
            snapshot_failed = True
            waiting_reason = error.classification
            waiting_message = issue_source_poll_error_message(config, error)
        else:
            if latest_snapshot != planned_snapshot:
                planned_snapshot = latest_snapshot
                emit_planned_snapshot_event(
                    observer=observer,
                    manifest=manifest,
                    snapshot=planned_snapshot,
                )

        try:
            issue = None
            if not snapshot_failed:
                issue = find_next_issue_for_execution(
                    config,
                    lock_manager=lock_manager,
                    lock_owner=lock_owner,
                    repository_root=manifest.repository_root,
                    manifest=manifest,
                )
            if snapshot_failed:
                pass
            else:
                waiting_reason = "no_actionable_issue"
                waiting_message = (
                    "jeeves: waiting for actionable issues in "
                    f"{issue_source_description(config.issue_source)}"
                )
        except ActionableIssueLocksError:
            issue = None
            waiting_reason = "issue_locked"
            waiting_message = (
                "jeeves: waiting for actionable issues in "
                f"{issue_source_description(config.issue_source)} "
                "(all actionable issues currently locked)"
            )
        except ProviderHttpError as error:
            issue = None
            waiting_reason = error.classification
            waiting_message = issue_source_poll_error_message(config, error)
        if issue is None:
            if waiting_message != idle_message:
                print(waiting_message, file=sys.stderr)
                emit_session_waiting_event(
                    observer=observer,
                    manifest=manifest,
                    message=waiting_message,
                    waiting_reason=waiting_reason,
                )
                idle_message = waiting_message
            wait_for_issue_source_poll(
                interruption_is_teardown_caused=interruption_is_teardown_caused,
            )
            continue

        if idle_message is not None:
            print(
                f"jeeves: resuming work on {issue_heading_title(issue.text)[0]}",
                file=sys.stderr,
            )
            idle_message = None

        iteration_ran = run_iteration(
            config,
            log,
            tmp_dir,
            backend,
            completed + 1,
            issue.issue_file,
            issue.text,
            manifest,
            issue.lock,
            issue.issue_ref,
            issue.source_url,
            issue.provider_name,
            issue.provider_issue_id,
            issue.provider_issue_ref,
            issue.source_label,
            issue.workfile_path,
            observer,
            interruption_is_teardown_caused,
            issue_work_context=issue.work_context,
            issue_lifecycle=issue.lifecycle,
        )
        if iteration_ran:
            completed += 1
            manifest.record_completed_iterations(completed)

    return completed
