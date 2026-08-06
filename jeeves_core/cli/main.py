from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, NoReturn

from jeeves_core.core.config import (
    ISSUE_SOURCE_POLL_SECONDS,
    BudgetConfig,
    Config,
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JeevesConfigError,
    JiraIssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
    WorktreeConfig,
    load_issue_source_from_json_config,
)
from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    PlannedTaskObserverEntry,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.redaction import build_redactor
from jeeves_core.core.tempfiles import make_temp_dir
from jeeves_core.core.terminal import (
    capture_current_thread_output,
    suppress_terminal_output,
)
from jeeves_core.execution.agent.opencode import (
    OpenCodeBackend,
    build_opencode_command,
    build_opencode_server_command,
)
from jeeves_core.execution.loop import (
    PLANNED_TASK_PREVIEW_LIMIT,
    InterruptedRunError,
    ResumeValidationError,
    build_stage_artifact_path,
    issue_heading_title,
    issue_lock_manager,
    planned_task_observer_entries,
    run_loop,
    stage_specs,
    validate_resume_plan,
    worktree_issue_actionable_filter,
)
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    InspectedIssueLock,
    IssueLockOwner,
)
from jeeves_core.issues.tracker import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    IssueLifecycle,
    active_acceptance_criteria_items,
    build_local_issue_work_context,
    issue_source_description,
    manifest_acceptance_criteria_records,
)
from jeeves_core.persistence.run_manifest import (
    RunManifest,
    deserialize_issue_source_config,
)
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError
from jeeves_core.providers.selection import (
    find_next_issue_for_planning,
    planned_issue_snapshot,
)
from jeeves_core.ui.state import TuiSessionStateStore

build_harness_app: Callable[..., Any] | None = None


class MissingTuiDependencyError(Exception):
    pass


def _load_build_harness_app() -> Callable[..., Any]:
    global build_harness_app

    if build_harness_app is not None:
        return build_harness_app

    try:
        from jeeves_core.ui.app import build_harness_app as loaded_build_harness_app
    except ModuleNotFoundError as error:
        if error.name == "textual":
            raise MissingTuiDependencyError from error
        raise

    build_harness_app = loaded_build_harness_app
    return loaded_build_harness_app


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive number") from error

    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return parsed


def validate_budget_float(name: str, value: float | None) -> None:
    if value is None:
        return
    if not math.isfinite(value) or value <= 0:
        die(
            f"{name} must be a finite positive number",
            classification="invalid_config",
        )


def format_path(path: Path) -> str:
    resolved = path.resolve()

    try:
        return str(resolved.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(resolved)


def emit_top_level_failure_event(
    *,
    observer: HarnessObserver,
    manifest: RunManifest,
    log_path: Path,
    details: FailureDetails,
) -> None:
    if details.issue_title is not None or details.stage is not None:
        return
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="failure",
            timestamp=utc_timestamp(),
            run_id=manifest.run_id,
            status="failed",
            failure_category=details.classification,
            failure_message=details.message,
            artifact_paths=(
                manifest.path,
                manifest.timeline_path,
                log_path,
                *details.artifact_paths,
            ),
        ),
    )


def _startup_lock_artifact_paths(lock: InspectedIssueLock) -> tuple[Path, ...]:
    artifact_paths = [lock.lock_path]
    if lock.artifact_path is not None:
        artifact_paths.append(lock.artifact_path)
    return tuple(artifact_paths)


def _format_startup_lock_audit_entry(lock: InspectedIssueLock) -> str:
    lock_label = format_path(lock.lock_path)
    if lock.record is None:
        return (
            f"- {lock_label}: lock file is unreadable or invalid; inspect it and "
            "repair or remove it manually before retrying"
        )

    artifact_label = (
        format_path(lock.artifact_path) if lock.artifact_path is not None else "unknown"
    )
    stale_reason = _startup_lock_cleanup_reason(lock)
    issue_label = lock.record.display_label
    workfile_label = format_path(Path(lock.record.issue_file))
    return (
        f'- {lock_label}: issue "{issue_label}" run '
        f"{lock.record.run_id} pid {lock.record.process_id} host "
        f"{lock.record.hostname} started {lock.record.started_at} "
        f"artifact {artifact_label} workfile {workfile_label}; {stale_reason}"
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


def _startup_lock_cleanup_reason(lock: InspectedIssueLock) -> str:
    if lock.record is None:
        return "lock file is unreadable or invalid"
    if lock.artifact_path is None or not lock.artifact_path.exists():
        return (
            "recorded artifact path is missing; inspect the lock and remove it "
            "manually before retrying"
        )
    return lock.stale_reason or "manual inspection required"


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
    recovery: StartupRecoveryEntry, issue_entry: object, field_name: str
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


def _startup_recovery_planned_entry(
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
            issue_entry.get("acceptance_state"), list
        )
        current_issue_cycle = (
            issue_entry.get("current_issue_cycle")
            if isinstance(issue_entry.get("current_issue_cycle"), int)
            else None
        )
        max_issue_cycles = (
            issue_entry.get("max_issue_cycles")
            if isinstance(issue_entry.get("max_issue_cycles"), int)
            else None
        )
        remaining_issue_cycles = (
            issue_entry.get("remaining_issue_cycles")
            if isinstance(issue_entry.get("remaining_issue_cycles"), int)
            else None
        )
        post_review_action = (
            issue_entry.get("post_review_action")
            if isinstance(issue_entry.get("post_review_action"), str)
            else None
        )
        post_review_target_cycle = (
            issue_entry.get("post_review_target_cycle")
            if isinstance(issue_entry.get("post_review_target_cycle"), int)
            else None
        )
    acceptance_criteria_items = tuple(
        active_acceptance_criteria_items(acceptance_records)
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
                recovery, issue_entry, "execution_issue_file"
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


def _merge_planned_task_entries(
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
            _startup_recovery_planned_entry(recovery, source_order=index)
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
                planned_tasks=_merge_planned_task_entries(
                    self._remaining_planned_entries(),
                    event.planned_tasks,
                ),
            )
        self._observer.on_event(event)


class _StoredResumeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *, on_error: Callable[[str], Any] | None = None) -> None:
        super().__init__(add_help=False)
        self._on_error = on_error

    def error(self, message: str) -> NoReturn:
        if self._on_error is None:
            super().error(message)
        self._on_error(f"stored resume arguments are invalid: {message}")
        raise AssertionError("unreachable")


def _stored_resume_parser(
    *, on_error: Callable[[str], Any] | None = None
) -> argparse.ArgumentParser:
    parser = _StoredResumeArgumentParser(on_error=on_error)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--issues-file", type=Path)
    parser.add_argument("--issues-dir", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--provider")
    parser.add_argument("--github-repo")
    parser.add_argument("--github-label", action="append", default=[])
    parser.add_argument("--github-claim-label")
    parser.add_argument("--github-done-label")
    parser.add_argument("--github-token-env")
    parser.add_argument("--github-api-base-url")
    parser.add_argument("--forgejo-base-url")
    parser.add_argument("--forgejo-repo")
    parser.add_argument("--forgejo-label", action="append", default=[])
    parser.add_argument("--forgejo-claim-label")
    parser.add_argument("--forgejo-done-label")
    parser.add_argument("--forgejo-token-env")
    parser.add_argument("--jira-base-url")
    parser.add_argument("--jira-jql")
    parser.add_argument("--jira-label", action="append", default=[])
    parser.add_argument("--jira-claim-label")
    parser.add_argument("--jira-done-label")
    parser.add_argument("--jira-bearer-token-env")
    parser.add_argument("--jira-username-env")
    parser.add_argument("--jira-token-env")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--keep-temp", action="store_true")
    display_mode_group = parser.add_mutually_exclusive_group()
    display_mode_group.add_argument(
        "--tui",
        action="store_const",
        dest="display_mode",
        const="tui",
    )
    display_mode_group.add_argument(
        "--no-tui",
        action="store_const",
        dest="display_mode",
        const="plain",
    )
    parser.set_defaults(display_mode="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--dry-run-artifact-dir", type=Path)
    parser.add_argument("--model", default="openai/gpt-5.4")
    parser.add_argument("--max-stage-tokens", type=positive_int)
    parser.add_argument("--max-run-tokens", type=positive_int)
    parser.add_argument("--max-stage-cost", type=positive_float)
    parser.add_argument("--max-run-cost", type=positive_float)
    parser.add_argument("--token-price-per-million", type=positive_float)
    parser.add_argument("--max-issue-cycles", type=positive_int, default=1)
    parser.add_argument("--quality-gate", action="append", default=[])
    parser.add_argument("--quality-gates-file", type=Path)
    parser.add_argument("--redaction-pattern", action="append", default=[])
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--worktree-dir", type=Path)
    parser.add_argument("--cleanup-worktree", action="store_true")
    return parser


_UNSET = object()


def _legacy_issue_source_from_stored_args(
    args: argparse.Namespace,
) -> IssueSourceConfig | None:
    configured_sources: list[str] = []
    if args.github_repo is not None:
        configured_sources.append("github")
    if args.forgejo_base_url is not None or args.forgejo_repo is not None:
        configured_sources.append("forgejo")
    if args.jira_base_url is not None or args.jira_jql is not None:
        configured_sources.append("jira")

    if not configured_sources:
        return None
    if len(configured_sources) > 1:
        raise argparse.ArgumentError(
            None,
            "configure exactly one issue source/provider; got "
            + ", ".join(configured_sources),
        )
    if args.paths:
        raise argparse.ArgumentError(None, "expected no positional arguments")

    if args.github_repo is not None:
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo=args.github_repo,
                eligibility_labels=tuple(args.github_label),
                claim_label=args.github_claim_label or "jeeves/in-progress",
                done_label=args.github_done_label or "jeeves/done",
                token_env=args.github_token_env or "GITHUB_TOKEN",
                api_base_url=args.github_api_base_url or "https://api.github.com",
            ),
        )

    if configured_sources[0] == "forgejo":
        if args.forgejo_base_url is None or args.forgejo_repo is None:
            raise argparse.ArgumentError(
                None,
                "stored Forgejo resume arguments require both "
                "--forgejo-base-url and --forgejo-repo",
            )
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            forgejo=ForgejoIssueSourceConfig(
                base_url=args.forgejo_base_url,
                repo=args.forgejo_repo,
                eligibility_labels=tuple(args.forgejo_label),
                claim_label=args.forgejo_claim_label or "jeeves/in-progress",
                done_label=args.forgejo_done_label or "jeeves/done",
                token_env=args.forgejo_token_env or "FORGEJO_TOKEN",
            ),
        )

    if args.jira_base_url is None or args.jira_jql is None:
        raise argparse.ArgumentError(
            None,
            "stored JIRA resume arguments require both --jira-base-url and --jira-jql",
        )
    return IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url=args.jira_base_url,
            jql=args.jira_jql,
            eligibility_labels=tuple(args.jira_label),
            claim_label=args.jira_claim_label or "jeeves-in-progress",
            done_label=args.jira_done_label or "jeeves-done",
            bearer_token_env=args.jira_bearer_token_env or "JIRA_BEARER_TOKEN",
            username_env=args.jira_username_env or "JIRA_EMAIL",
            token_env=args.jira_token_env or "JIRA_TOKEN",
        ),
    )


def _issue_source_from_stored_resume_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None,
) -> IssueSourceConfig:
    legacy_issue_source = _legacy_issue_source_from_stored_args(args)
    if legacy_issue_source is not None:
        return legacy_issue_source
    return _build_issue_source_config(args, base_dir=base_dir)


def _runtime_and_opencode_from_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None = None,
    dry_run: bool | None = None,
    dry_run_artifact_dir: Path | None | object = _UNSET,
    resume_manifest: Path | None | object = _UNSET,
) -> tuple[RuntimeConfig, OpenCodeConfig]:
    quality_gates_file = args.quality_gates_file
    if quality_gates_file is not None and base_dir is not None:
        quality_gates_file = _resolve_path_arg(
            str(quality_gates_file), base_dir=base_dir
        )
    quality_gates = list(args.quality_gate or [])
    if quality_gates_file is not None:
        quality_gates.extend(load_quality_gate_commands(quality_gates_file))
    worktree_dir = args.worktree_dir
    if worktree_dir is not None and base_dir is not None:
        worktree_dir = _resolve_path_arg(str(worktree_dir), base_dir=base_dir)
    resolved_dry_run_artifact_dir = args.dry_run_artifact_dir
    if dry_run_artifact_dir is not _UNSET:
        resolved_dry_run_artifact_dir = dry_run_artifact_dir
    if resolved_dry_run_artifact_dir is not None and base_dir is not None:
        resolved_dry_run_artifact_dir = _resolve_path_arg(
            str(resolved_dry_run_artifact_dir), base_dir=base_dir
        )
    resolved_resume_manifest = args.resume
    if resume_manifest is not _UNSET:
        resolved_resume_manifest = resume_manifest

    return (
        RuntimeConfig(
            max_issue_cycles=getattr(args, "max_issue_cycles", 1),
            debug=args.debug,
            keep_temp=args.keep_temp,
            display_mode=args.display_mode,
            dry_run=args.dry_run if dry_run is None else dry_run,
            dry_run_artifact_dir=resolved_dry_run_artifact_dir,
            resume_manifest=resolved_resume_manifest,
            budgets=BudgetConfig(
                max_stage_tokens=args.max_stage_tokens,
                max_run_tokens=args.max_run_tokens,
                max_stage_cost=args.max_stage_cost,
                max_run_cost=args.max_run_cost,
                token_price_per_million=args.token_price_per_million,
            ),
            quality_gates=tuple(quality_gates),
            redaction_patterns=tuple(args.redaction_pattern or []),
            worktree=WorktreeConfig(
                root_dir=worktree_dir,
                cleanup=args.cleanup_worktree,
            ),
        ),
        OpenCodeConfig(model=args.model),
    )


def _config_from_resume_manifest(
    manifest: RunManifest,
    *,
    resume_manifest: Path,
    dry_run: bool,
    dry_run_artifact_dir: Path | None,
    on_error: Callable[[str], Any],
) -> Config:
    resume_args = _stored_resume_parser(on_error=on_error).parse_args(
        manifest.command_line_inputs
    )
    if resume_args.resume is not None:
        on_error("stored resume command cannot include --resume")
    if manifest.issue_source_payload is not None:
        try:
            issue_source = deserialize_issue_source_config(
                manifest.issue_source_payload
            )
        except (AttributeError, ImportError, TypeError, ValueError) as error:
            on_error(f"stored issue source cannot be restored: {error}")
            raise AssertionError("unreachable") from error
    else:
        try:
            issue_source = _issue_source_from_stored_resume_args(
                resume_args,
                base_dir=manifest.cwd,
            )
        except argparse.ArgumentError as error:
            on_error(str(error))
            raise AssertionError("unreachable") from error
    try:
        runtime, opencode = _runtime_and_opencode_from_args(
            resume_args,
            base_dir=manifest.cwd,
            dry_run=dry_run,
            dry_run_artifact_dir=dry_run_artifact_dir,
            resume_manifest=resume_manifest,
        )
    except argparse.ArgumentError as error:
        on_error(str(error))
        raise AssertionError("unreachable") from error
    return Config(
        issue_source=issue_source,
        runtime=runtime,
        opencode=opencode,
    )


def _resume_issue_lifecycle(
    config: Config, manifest: RunManifest
) -> IssueLifecycle | None:
    rehydrate = getattr(config.issue_source, "resume_issue_lifecycle", None)
    if not callable(rehydrate):
        return None
    lifecycle = rehydrate(manifest)
    if lifecycle is None:
        return None
    if not isinstance(lifecycle, IssueLifecycle):
        raise TypeError("resume issue lifecycle must return IssueLifecycle or None")
    return lifecycle


def _stale_startup_issue_locks(repository_root: Path) -> tuple[InspectedIssueLock, ...]:
    return tuple(
        lock
        for lock in issue_lock_manager(repository_root).inventory()
        if lock.stale_reason is not None
    )


def _load_startup_recovery_queue(
    stale_locks: tuple[InspectedIssueLock, ...],
) -> StartupRecoveryQueue:
    queue: list[StartupRecoveryEntry] = []
    actionable_locks: list[InspectedIssueLock] = []
    for lock in stale_locks:
        if lock.record is None:
            actionable_locks.append(lock)
            continue
        if lock.artifact_path is None or not lock.artifact_path.exists():
            actionable_locks.append(lock)
            continue
        manifest = load_resume_manifest(lock.artifact_path)
        config = _config_from_resume_manifest(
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


def auto_resume_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
) -> None:
    stale_locks = _stale_startup_issue_locks(repository_root)
    if not stale_locks:
        return
    recovery_queue = _load_startup_recovery_queue(stale_locks)
    if recovery_queue.actionable_locks:
        audit_startup_issue_locks(repository_root, observer=observer)
    for recovery in recovery_queue.recoveries:
        _run_configured_main(
            recovery.config,
            observer=observer,
            command_line_inputs=["--resume", str(recovery.manifest.path)],
        )


def _run_plain_startup_recovery_if_needed(
    config: Config,
    *,
    repository_root: Path,
    observer: HarnessObserver,
) -> None:
    if config.runtime.resume_manifest is not None:
        return
    if config.runtime.dry_run:
        audit_startup_issue_locks(repository_root, observer=observer)
        return
    auto_resume_startup_issue_locks(repository_root, observer=observer)


def audit_startup_issue_locks(
    repository_root: Path,
    *,
    observer: HarnessObserver,
) -> None:
    stale_locks = _stale_startup_issue_locks(repository_root)
    if not stale_locks:
        return

    details = FailureDetails(
        classification="issue_locked",
        message=(
            "startup stale lock audit found actionable locks:\n"
            + "\n".join(_format_startup_lock_audit_entry(lock) for lock in stale_locks)
        ),
        artifact_paths=tuple(
            path for lock in stale_locks for path in _startup_lock_artifact_paths(lock)
        ),
    )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="failure",
            timestamp=utc_timestamp(),
            status="failed",
            failure_category=details.classification,
            failure_message=details.message,
            artifact_paths=details.artifact_paths,
        ),
    )
    emit_observer_event(
        observer,
        HarnessEvent(
            event_type="session_finished",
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


def in_git_repository(cwd: Path) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=False,
        text=True,
        cwd=cwd,
    )
    return result.returncode == 0


def git_repository_root(cwd: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=True,
        text=True,
        cwd=cwd,
    )
    return Path(result.stdout.strip()).resolve()


def _resolve_path_arg(value: str, *, base_dir: Path | None) -> Path:
    path = Path(value)
    if path.is_absolute() or base_dir is None:
        return path
    return (base_dir / path).resolve()


def _build_issue_source_config(
    args: argparse.Namespace,
    *,
    base_dir: Path | None,
) -> IssueSourceConfig:
    issues_file = args.issues_file
    issues_dir = args.issues_dir
    config_path = args.config

    if issues_file is not None and base_dir is not None:
        issues_file = _resolve_path_arg(str(issues_file), base_dir=base_dir)
    if issues_dir is not None and base_dir is not None:
        issues_dir = _resolve_path_arg(str(issues_dir), base_dir=base_dir)
    if config_path is not None and base_dir is not None:
        config_path = _resolve_path_arg(str(config_path), base_dir=base_dir)

    configured_sources: list[str] = []
    if issues_file is not None:
        configured_sources.append("--issues-file")
    if issues_dir is not None:
        configured_sources.append("--issues-dir")
    if config_path is not None or args.provider is not None:
        configured_sources.append("--config/--provider")

    if len(configured_sources) > 1:
        raise argparse.ArgumentError(
            None,
            "configure exactly one issue source/provider; got "
            + ", ".join(configured_sources),
        )

    path_args = list(args.paths)
    if issues_file is not None and issues_dir is not None:
        raise argparse.ArgumentError(
            None,
            (
                "configure exactly one issue source/provider; got "
                "--issues-file, --issues-dir"
            ),
        )

    if issues_file is not None or issues_dir is not None:
        if path_args:
            raise argparse.ArgumentError(None, "expected no positional arguments")
        return IssueSourceConfig(issues_file=issues_file, issues_dir=issues_dir)

    if config_path is not None or args.provider is not None:
        if config_path is None or args.provider is None:
            raise argparse.ArgumentError(
                None,
                "--config and --provider must be provided together",
            )
        if path_args:
            raise argparse.ArgumentError(None, "expected no positional arguments")
        try:
            return load_issue_source_from_json_config(config_path, args.provider)
        except JeevesConfigError as error:
            raise argparse.ArgumentError(None, str(error)) from error

    if len(path_args) == 1:
        return IssueSourceConfig(
            issues_file=_resolve_path_arg(path_args[0], base_dir=base_dir),
            issues_dir=None,
        )
    raise argparse.ArgumentError(None, "expected ISSUES_FILE")


def load_quality_gate_commands(path: Path) -> tuple[str, ...]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise argparse.ArgumentError(
            None,
            f"cannot read quality gates file {format_path(path)} "
            f"({error.strerror or error})",
        ) from error

    return tuple(
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    )


def _parse_config_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None = None,
) -> Config:
    issue_source = _build_issue_source_config(
        args,
        base_dir=base_dir,
    )
    runtime, opencode = _runtime_and_opencode_from_args(args, base_dir=base_dir)

    return Config(
        issue_source=issue_source,
        runtime=runtime,
        opencode=opencode,
    )


def load_resume_manifest(path: Path) -> RunManifest:
    try:
        manifest = RunManifest.load(path)
    except FileNotFoundError:
        die(
            f"manifest not found: {format_path(path)}",
            classification="resume_manifest_not_found",
        )
    except json.JSONDecodeError as error:
        die(
            f"manifest is not valid JSON: {format_path(path)} ({error.msg})",
            classification="resume_manifest_invalid",
        )
    except OSError as error:
        die(
            f"cannot read manifest {format_path(path)} ({error.strerror or error})",
            classification="resume_manifest_unreadable",
        )
    return manifest


@dataclass(frozen=True)
class DryRunStagePlan:
    name: str
    prompt_snapshot: Path | None
    raw_output: Path | None
    run_command: list[str]


@dataclass(frozen=True)
class DryRunPlan:
    issue_file: Path
    issue_title: str
    issue_source_ref: str
    provider_description: str
    workfile_path: Path
    stages: tuple[DryRunStagePlan, ...]
    server_command: list[str]
    iteration_number: int
    resume_stage: str | None = None


class BackendCancellationHandle:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._backend: OpenCodeBackend | None = None
        self._requested = False

    def _claim_backend_for_cancel(self) -> OpenCodeBackend | None:
        backend = self._backend
        if backend is None:
            return None
        self._backend = None
        return backend

    @property
    def requested(self) -> bool:
        with self._lock:
            return self._requested

    def bind(self, backend: OpenCodeBackend) -> None:
        backend_to_cancel: OpenCodeBackend | None = None
        with self._lock:
            self._backend = backend
            if self._requested:
                backend_to_cancel = self._claim_backend_for_cancel()
        if backend_to_cancel is not None:
            self._cancel_backend(backend_to_cancel)

    def unbind(self, backend: OpenCodeBackend) -> None:
        with self._lock:
            if self._backend is backend:
                self._backend = None

    def request(self) -> None:
        with self._lock:
            self._requested = True

    def cancel(self) -> None:
        backend: OpenCodeBackend | None = None
        with self._lock:
            self._requested = True
            backend = self._claim_backend_for_cancel()
        if backend is None:
            return
        self._cancel_backend(backend)

    def _cancel_backend(self, backend: OpenCodeBackend) -> None:
        cancel = getattr(backend, "cancel", None)
        if callable(cancel):
            cancel()
            return
        close = getattr(backend, "close", None)
        if callable(close):
            close()


@dataclass
class TuiWorkerResult:
    exit_code: int | None = None
    error: BaseException | None = None
    teardown_interrupt_requested: bool = False


class TuiObserverBridge:
    def __init__(
        self,
        *,
        state_store: TuiSessionStateStore,
        downstream: HarnessObserver,
        dispatch_to_app: Callable[..., None],
    ) -> None:
        self._state_store = state_store
        self._downstream = downstream
        self._dispatch_to_app = dispatch_to_app

    def on_event(self, event: HarnessEvent) -> None:
        self._dispatch_to_app(self._state_store.on_event, event)
        self._downstream.on_event(event)


def _local_issue_source_signature(
    config: IssueSourceConfig,
) -> tuple[tuple[str, int, int], ...] | None:
    issue_paths = config.issue_files()
    if not issue_paths:
        return None

    signature: list[tuple[str, int, int]] = []
    for path in issue_paths:
        try:
            stat_result = path.stat()
        except OSError:
            continue
        signature.append((str(path), stat_result.st_mtime_ns, stat_result.st_size))
    return tuple(signature)


def _planned_task_entries_signature(
    planned_tasks: tuple[PlannedTaskObserverEntry, ...],
) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (
            entry.issue_file,
            entry.issue_title,
            entry.issue_heading,
            entry.status,
            entry.source_order,
            entry.acceptance_completed,
            entry.acceptance_total,
            entry.acceptance_criteria_items,
            entry.acceptance_records,
            entry.has_persisted_acceptance_state,
            entry.acceptance_issue_status,
            entry.current_issue_cycle,
            entry.max_issue_cycles,
            entry.remaining_issue_cycles,
            entry.post_review_action,
            entry.post_review_target_cycle,
        )
        for entry in planned_tasks
    )


def _path_file_signature(path: Path | None) -> tuple[str, int, int] | None:
    if path is None:
        return None
    try:
        stat_result = path.stat()
    except OSError:
        return None
    return (str(path.resolve()), stat_result.st_mtime_ns, stat_result.st_size)


class TuiPlannedTaskRefresher:
    def __init__(
        self,
        *,
        config: Config,
        state_store: TuiSessionStateStore,
        observer: HarnessObserver,
        stop_event: threading.Event,
        completed_iterations: int,
        repository_root: Path | None = None,
        poll_seconds: float = ISSUE_SOURCE_POLL_SECONDS,
    ) -> None:
        self._config = config
        self._state_store = state_store
        self._observer = observer
        self._stop_event = stop_event
        self._poll_seconds = poll_seconds
        self._completed_iterations = completed_iterations
        lock_root = (repository_root or Path.cwd()).resolve()
        self._repository_root = lock_root
        self._lock_manager = issue_lock_manager(lock_root)
        self._last_issue_signature = _local_issue_source_signature(config.issue_source)
        self._last_manifest_signature: tuple[str, int, int] | None = None
        self._last_manifest: RunManifest | None = None
        manifest_signature, manifest = self._current_manifest_snapshot()
        self._last_manifest_signature = manifest_signature
        self._last_waiting_error: tuple[str, str] | None = None
        try:
            self._last_snapshot_signature = self._snapshot_signature(manifest=manifest)
        except ProviderHttpError as error:
            waiting_message = self._provider_waiting_message(error)
            self._last_snapshot_signature = ()
            self._last_waiting_error = (error.classification, waiting_message)
            self._emit_waiting_event(
                classification=error.classification,
                message=waiting_message,
            )

    def _remaining_planned_slots(self) -> int | None:
        return PLANNED_TASK_PREVIEW_LIMIT

    def _current_manifest_snapshot(
        self,
    ) -> tuple[tuple[str, int, int] | None, RunManifest | None]:
        manifest_path = self._state_store.state.manifest_path
        manifest_signature = _path_file_signature(manifest_path)
        if manifest_signature is None or manifest_path is None:
            self._last_manifest = None
            return None, None
        try:
            manifest = RunManifest.load(manifest_path)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return self._last_manifest_signature, self._last_manifest
        self._last_manifest = manifest
        return manifest_signature, manifest

    def _snapshot_signature(
        self, *, manifest: RunManifest | None = None
    ) -> tuple[tuple[object, ...], ...]:
        snapshot = planned_issue_snapshot(
            self._config.issue_source,
            limit=self._remaining_planned_slots(),
            lock_manager=self._lock_manager,
            owner=None,
            include_issue=worktree_issue_actionable_filter(
                config=self._config,
                repository_root=self._repository_root,
            ),
        )
        return _planned_task_entries_signature(
            planned_task_observer_entries(snapshot, manifest=manifest)
        )

    def _provider_waiting_message(self, error: ProviderHttpError) -> str:
        provider_description = issue_source_description(self._config.issue_source)
        if self._config.issue_source.github is not None:
            from jeeves_core.providers.github import github_provider_error_message

            detail = github_provider_error_message(error)
        elif self._config.issue_source.forgejo is not None:
            from jeeves_core.providers.forgejo import forgejo_provider_error_message

            detail = forgejo_provider_error_message(error)
        elif self._config.issue_source.jira is not None:
            from jeeves_core.providers.jira import jira_provider_error_message

            detail = jira_provider_error_message(error)
        else:
            detail = error.message
        return (
            "jeeves: waiting for actionable issues in "
            f"{provider_description} ({detail})"
        )

    def _emit_waiting_event(self, *, classification: str, message: str) -> None:
        self._observer.on_event(
            HarnessEvent(
                event_type="session_waiting",
                timestamp=utc_timestamp(),
                run_id=self._state_store.state.run_id,
                status="waiting",
                failure_category=classification,
                message=message,
            )
        )

    def run(self) -> None:
        while not self._stop_event.wait(self._poll_seconds):
            self.poll_once()

    def poll_once(self) -> bool:
        current_issue_signature = _local_issue_source_signature(
            self._config.issue_source
        )
        manifest_signature, manifest = self._current_manifest_snapshot()
        if current_issue_signature is not None:
            if (
                current_issue_signature == self._last_issue_signature
                and manifest_signature == self._last_manifest_signature
            ):
                return False

        try:
            snapshot = planned_issue_snapshot(
                self._config.issue_source,
                limit=self._remaining_planned_slots(),
                lock_manager=self._lock_manager,
                owner=None,
                include_issue=worktree_issue_actionable_filter(
                    config=self._config,
                    repository_root=self._repository_root,
                ),
            )
        except ProviderHttpError as error:
            waiting_message = self._provider_waiting_message(error)
            waiting_error = (error.classification, waiting_message)
            if waiting_error == self._last_waiting_error:
                return False
            self._last_waiting_error = waiting_error
            self._emit_waiting_event(
                classification=error.classification,
                message=waiting_message,
            )
            return True

        had_waiting_error = self._last_waiting_error is not None
        self._last_waiting_error = None
        planned_tasks = planned_task_observer_entries(snapshot, manifest=manifest)
        snapshot_signature = _planned_task_entries_signature(planned_tasks)
        if (
            snapshot_signature == self._last_snapshot_signature
            and not had_waiting_error
        ):
            self._last_issue_signature = current_issue_signature
            self._last_manifest_signature = manifest_signature
            return False
        self._last_issue_signature = current_issue_signature
        self._last_manifest_signature = manifest_signature
        self._last_snapshot_signature = snapshot_signature
        self._observer.on_event(
            HarnessEvent(
                event_type="planned_task_snapshot_available",
                timestamp=utc_timestamp(),
                run_id=self._state_store.state.run_id,
                status="available",
                planned_tasks=planned_tasks,
            )
        )
        return True


def hydrate_tui_state_from_manifest(
    state_store: TuiSessionStateStore,
    manifest: RunManifest,
) -> None:
    state_store.hydrate_from_manifest(
        manifest_data=manifest.data,
        artifact_dir=manifest.artifact_dir,
    )


def run_with_tui(
    config: Config,
    *,
    observer: HarnessObserver,
    command_line_inputs: list[str],
) -> int:
    state_store = TuiSessionStateStore()
    resume_manifest = None
    startup_recoveries: tuple[StartupRecoveryEntry, ...] = ()
    if config.runtime.resume_manifest is None:
        repository_root = git_repository_root(Path.cwd())
        stale_locks = _stale_startup_issue_locks(repository_root)
        recovery_queue = _load_startup_recovery_queue(stale_locks)
        if recovery_queue.actionable_locks:
            audit_startup_issue_locks(repository_root, observer=observer)
        startup_recoveries = recovery_queue.recoveries
        if startup_recoveries:
            resume_manifest = startup_recoveries[0].manifest
            hydrate_tui_state_from_manifest(
                state_store,
                resume_manifest,
            )
    if config.runtime.resume_manifest is not None:
        resume_manifest = load_resume_manifest(config.runtime.resume_manifest)
        hydrate_tui_state_from_manifest(
            state_store,
            resume_manifest,
        )

    cancellation_handle = BackendCancellationHandle()
    worker_result = TuiWorkerResult()
    worker_done = threading.Event()
    worker_started = threading.Event()
    refresh_stop = threading.Event()
    worker_thread: threading.Thread | None = None
    refresh_thread: threading.Thread | None = None
    cleanup_lock = threading.Lock()
    cancellation_requested = False
    cancellation_thread: threading.Thread | None = None
    cancellation_error: BaseException | None = None

    def start_worker(app: Any) -> None:
        nonlocal refresh_thread, worker_thread

        def dispatch_to_app(callback: Any, *args: object) -> None:
            try:
                app.call_from_thread(callback, *args)
            except RuntimeError:
                callback(*args)

        bridge = TuiObserverBridge(
            state_store=state_store,
            downstream=observer,
            dispatch_to_app=dispatch_to_app,
        )
        recovery_observer = (
            StartupRecoveryObserver(bridge, startup_recoveries)
            if startup_recoveries
            else None
        )
        startup_bridge: HarnessObserver = recovery_observer or bridge

        def worker() -> None:
            suppressed_output = io.StringIO()
            try:
                with (
                    suppress_terminal_output(),
                    capture_current_thread_output(suppressed_output),
                ):
                    if recovery_observer is not None:
                        recovery_observer.emit_remaining_snapshot(
                            run_id=state_store.state.run_id,
                        )
                        for index, recovery in enumerate(startup_recoveries):
                            recovery_observer.set_active_index(index)
                            recovery_observer.emit_remaining_snapshot(
                                run_id=state_store.state.run_id
                                or recovery.manifest.run_id,
                            )
                            _run_configured_main(
                                recovery.config,
                                observer=startup_bridge,
                                command_line_inputs=[
                                    "--resume",
                                    str(recovery.manifest.path),
                                ],
                                cancellation_handle=cancellation_handle,
                            )
                            recovery_observer.set_active_index(index + 1)
                            if cancellation_handle.requested:
                                raise InterruptedRunError(teardown_caused=True)
                    worker_result.exit_code = _run_configured_main(
                        config,
                        observer=startup_bridge,
                        command_line_inputs=command_line_inputs,
                        cancellation_handle=cancellation_handle,
                    )
            except (InterruptedRunError, KeyboardInterrupt) as error:
                worker_result.error = error
                worker_result.teardown_interrupt_requested = bool(
                    isinstance(error, InterruptedRunError) and error.teardown_caused
                )
            except BaseException as error:
                worker_result.error = error
            finally:
                worker_done.set()

        local_issue_file_exists = (
            config.issue_source.issues_file is not None
            and config.issue_source.issues_file.exists()
        )
        if (
            local_issue_file_exists
            or config.issue_source.issues_dir is not None
            or not config.issue_source.is_local
        ):
            repository_root = git_repository_root(Path.cwd())
            refresher = TuiPlannedTaskRefresher(
                config=config,
                state_store=state_store,
                observer=startup_bridge,
                stop_event=refresh_stop,
                completed_iterations=(
                    resume_manifest.completed_iterations
                    if config.runtime.resume_manifest is not None
                    and resume_manifest is not None
                    else 0
                ),
                repository_root=repository_root,
            )
            refresh_thread = threading.Thread(target=refresher.run, daemon=True)
            refresh_thread.start()
        worker_thread = threading.Thread(target=worker, daemon=True)
        worker_started.set()
        worker_thread.start()

    def request_tui_teardown() -> None:
        nonlocal cancellation_requested, cancellation_thread, cancellation_error
        with cleanup_lock:
            refresh_stop.set()
            if (
                worker_started.is_set()
                and not worker_done.is_set()
                and not cancellation_requested
            ):
                cancellation_requested = True
                cancellation_handle.request()

                def cancel_backend() -> None:
                    nonlocal cancellation_error
                    try:
                        cancellation_handle.cancel()
                    except BaseException as error:
                        cancellation_error = error

                cancellation_thread = threading.Thread(
                    target=cancel_backend,
                    daemon=True,
                )
                cancellation_thread.start()

    def cleanup_after_tui_exit() -> None:
        request_tui_teardown()
        with cleanup_lock:
            if worker_started.is_set():
                worker_done.wait()

    app_factory = _load_build_harness_app()
    app = app_factory(
        state_store,
        on_mount_callback=start_worker,
        on_quit_requested=request_tui_teardown,
    )
    app_error: BaseException | None = None
    try:
        app.run()
    except BaseException as error:
        app_error = error
    finally:
        cleanup_after_tui_exit()

    if refresh_thread is not None:
        refresh_thread.join()
    if worker_thread is not None:
        worker_thread.join()
    if cancellation_thread is not None:
        cancellation_thread.join()

    if worker_result.error is not None:
        if (
            app_error is not None
            and worker_result.teardown_interrupt_requested
            and isinstance(worker_result.error, InterruptedRunError)
        ):
            raise app_error
        if isinstance(worker_result.error, JeevesExit):
            details = worker_result.error.details
            die(
                details.message,
                classification=details.classification,
                issue_title=details.issue_title,
                stage=details.stage,
                artifact_paths=details.artifact_paths,
            )
        raise worker_result.error
    if cancellation_error is not None:
        raise cancellation_error
    if app_error is not None:
        raise app_error
    return worker_result.exit_code or 0


def build_dry_run_plan(config: Config) -> DryRunPlan | None:
    iteration_number = 1
    planned_stage_specs = stage_specs()
    resume_stage = None
    issue_source_ref: str
    workfile_path: Path
    if config.runtime.resume_manifest is not None:
        manifest = load_resume_manifest(config.runtime.resume_manifest)
        try:
            resume_plan = validate_resume_plan(
                config,
                manifest,
                sync_issue_file=False,
            )
        except ResumeValidationError as error:
            die(error.detail, classification=error.classification)
        issue_file = resume_plan.issue_file
        issue_title = resume_plan.issue_title
        issue_source_ref = resume_plan.issue_work_context.source_display_ref
        workfile_path = resume_plan.issue_work_context.workfile_path
        iteration_number = resume_plan.iteration_number
        planned_stage_specs = planned_stage_specs[resume_plan.start_stage_index :]
        resume_stage = stage_specs()[resume_plan.start_stage_index].name
    else:
        repository_root = git_repository_root(Path.cwd())
        try:
            issue = find_next_issue_for_planning(
                config.issue_source,
                lock_manager=issue_lock_manager(repository_root),
                owner=IssueLockOwner.for_run(
                    run_id="dry-run",
                    artifact_path=Path.cwd() / "run-manifest.json",
                ),
                include_issue=worktree_issue_actionable_filter(
                    config=config,
                    repository_root=repository_root,
                ),
            )
        except ActionableIssueLocksError as error:
            die(
                error.conflicts[0].reason,
                classification="issue_locked",
                artifact_paths=(error.conflicts[0].lock_path,),
            )
        if issue is None:
            return None

        issue_work_context = issue.work_context or build_local_issue_work_context(
            issue.issue_file, issue.text
        )
        issue_file = issue_work_context.workfile_path
        issue_source_ref = issue_work_context.source_display_ref
        workfile_path = issue_work_context.workfile_path
        selected_issue_text = issue_work_context.selected_issue_text or issue.text
        _issue_heading, issue_title = issue_heading_title(selected_issue_text)

    artifact_dir = config.runtime.dry_run_artifact_dir
    stages: list[DryRunStagePlan] = []
    for spec in planned_stage_specs:
        prompt_snapshot = None
        raw_output = None
        if artifact_dir is not None:
            prompt_snapshot = build_stage_artifact_path(
                artifact_dir,
                iteration_number,
                spec.artifact_slug,
                "prompt.md",
            )
            raw_output = build_stage_artifact_path(
                artifact_dir,
                iteration_number,
                spec.artifact_slug,
                "output",
            )
        stages.append(
            DryRunStagePlan(
                name=spec.name,
                prompt_snapshot=prompt_snapshot,
                raw_output=raw_output,
                run_command=build_opencode_command(
                    "<opencode-web-url>",
                    config.opencode.model,
                    f"<{spec.name} prompt>",
                    cwd=Path.cwd(),
                ),
            )
        )

    return DryRunPlan(
        issue_file=issue_file,
        issue_title=issue_title,
        issue_source_ref=issue_source_ref,
        provider_description=issue_source_description(config.issue_source),
        workfile_path=workfile_path,
        stages=tuple(stages),
        server_command=build_opencode_server_command(),
        iteration_number=iteration_number,
        resume_stage=resume_stage,
    )


def shlex_join(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def print_dry_run_plan(config: Config) -> None:
    plan = build_dry_run_plan(config)
    if plan is None:
        print(
            "jeeves: no actionable issue currently available in "
            f"{issue_source_description(config.issue_source)}"
        )
        return

    print("Dry run: valid plan")
    print(f"Issue source: {plan.provider_description}")
    print(f"Issue source ref: {plan.issue_source_ref}")
    print(f"Issue title: {plan.issue_title}")
    print(f"Workfile: {format_path(plan.workfile_path)}")
    if plan.resume_stage is not None:
        print(f"Resume iteration: {plan.iteration_number}")
        print(f"Resume stage: {plan.resume_stage}")
    print("Stages: " + ", ".join(stage.name for stage in plan.stages))
    if config.runtime.dry_run_artifact_dir is None:
        print("Artifact destinations: unavailable unless --dry-run-artifact-dir is set")
    else:
        print(f"Artifact dir: {format_path(config.runtime.dry_run_artifact_dir)}")
        for stage in plan.stages:
            assert stage.prompt_snapshot is not None
            assert stage.raw_output is not None
            print(f"{stage.name} prompt snapshot: {format_path(stage.prompt_snapshot)}")
            print(f"{stage.name} raw output: {format_path(stage.raw_output)}")

    print("Backend server command: " + shlex_join(plan.server_command))
    for stage in plan.stages:
        print(f"Backend {stage.name} command: {shlex_join(stage.run_command)}")


def validate_runtime_issue_source_support(config: Config) -> None:
    if (
        config.issue_source.is_local
        or config.issue_source.github is not None
        or config.issue_source.forgejo is not None
        or config.issue_source.jira is not None
    ):
        return
    die(
        "remote issue provider execution is not implemented yet for "
        f"{config.issue_source.provider_definition.label}; use --issues-file "
        "or --issues-dir for execution and dry-run",
        classification="invalid_config",
    )


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        usage=(
            "%(prog)s [--issues-file ISSUES_FILE] [--issues-dir ISSUES_DIR] "
            "\n"
            "       %(prog)s --config JEEVES_JSON --provider NAME\n"
            "       %(prog)s ISSUES_FILE\n"
            "       %(prog)s --resume MANIFEST_PATH"
        ),
        description=(
            "Run opencode against incomplete issues from local Markdown files or "
            "providers declared in JSON config. Provider configuration only "
            "selects issues and labels; it does not imply editing remote issue "
            "bodies."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="positional arguments; see usage forms above",
    )
    parser.add_argument("--issues-file", type=Path, help="read issues from one file")
    parser.add_argument(
        "--issues-dir", type=Path, help="read issues from files in a directory"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="read named provider definitions from JSON config file",
    )
    parser.add_argument(
        "--provider",
        help="provider name from JSON config file",
    )
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--keep-temp", action="store_true")
    display_mode_group = parser.add_mutually_exclusive_group()
    display_mode_group.add_argument(
        "--tui",
        action="store_const",
        dest="display_mode",
        const="tui",
        help="force interactive Textual display mode",
    )
    display_mode_group.add_argument(
        "--no-tui",
        action="store_const",
        dest="display_mode",
        const="plain",
        help="force plain terminal output",
    )
    parser.set_defaults(display_mode="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--dry-run-artifact-dir",
        type=Path,
        help="print planned artifact destinations under PATH without creating files",
    )
    parser.add_argument("--model", default="openai/gpt-5.4")
    parser.add_argument("--max-stage-tokens", type=positive_int)
    parser.add_argument("--max-run-tokens", type=positive_int)
    parser.add_argument("--max-stage-cost", type=positive_float)
    parser.add_argument("--max-run-cost", type=positive_float)
    parser.add_argument("--token-price-per-million", type=positive_float)
    parser.add_argument(
        "--max-issue-cycles",
        type=positive_int,
        default=1,
        help=(
            "maximum implementation/review cycles allowed for one selected issue; "
            "the first pass counts as cycle 1"
        ),
    )
    parser.add_argument(
        "--quality-gate",
        action="append",
        default=[],
        help="shell command to run after implementation and before review; repeatable",
    )
    parser.add_argument(
        "--quality-gates-file",
        type=Path,
        help="read one quality gate command per non-empty line",
    )
    parser.add_argument(
        "--redaction-pattern",
        action="append",
        default=[],
        help=(
            "extra regex pattern to redact in normalized logs and manifests; repeatable"
        ),
    )
    parser.add_argument(
        "--resume", type=Path, help="resume an interrupted run manifest"
    )
    parser.add_argument(
        "--worktree-dir",
        type=Path,
        help="create or reuse deterministic per-issue git worktrees under PATH",
    )
    parser.add_argument(
        "--cleanup-worktree",
        action="store_true",
        help="remove clean isolated worktree after successful issue run",
    )
    args = parser.parse_args(argv)

    if args.resume is not None:
        if (
            args.issues_file is not None
            or args.issues_dir is not None
            or args.config is not None
            or args.provider is not None
            or args.paths
        ):
            parser.error(
                "--resume cannot be combined with issue source or other "
                "positional arguments"
            )
        manifest = load_resume_manifest(args.resume)
        return _config_from_resume_manifest(
            manifest,
            resume_manifest=args.resume,
            dry_run=args.dry_run,
            dry_run_artifact_dir=args.dry_run_artifact_dir,
            on_error=parser.error,
        )

    try:
        return _parse_config_args(args)
    except argparse.ArgumentError as error:
        parser.error(str(error))


def validate_config(config: Config) -> None:
    if not in_git_repository(Path.cwd()):
        die(
            "current working directory is not inside a git repository: "
            f"{format_path(Path.cwd())}"
        )

    if config.github is not None:
        if not os.environ.get(config.github.token_env):
            die(
                f"GitHub token env is not set: {config.github.token_env}",
                classification="invalid_config",
            )
    elif config.forgejo is not None:
        if not os.environ.get(config.forgejo.token_env):
            die(
                f"Forgejo token env is not set: {config.forgejo.token_env}",
                classification="invalid_config",
            )
    elif config.jira is not None:
        if os.environ.get(config.jira.bearer_token_env):
            pass
        elif not os.environ.get(config.jira.username_env):
            die(
                f"JIRA username env is not set: {config.jira.username_env}",
                classification="invalid_config",
            )
        elif not os.environ.get(config.jira.token_env):
            die(
                f"JIRA token env is not set: {config.jira.token_env}",
                classification="invalid_config",
            )
    elif config.issue_source.issues_file is not None:
        if not config.issue_source.issues_file.is_file() or not os.access(
            config.issue_source.issues_file, os.R_OK
        ):
            die(
                "issues file is not readable: "
                f"{format_path(config.issue_source.issues_file)}"
            )
    elif config.issue_source.issues_dir is not None:
        if not config.issue_source.issues_dir.is_dir() or not os.access(
            config.issue_source.issues_dir, os.R_OK | os.X_OK
        ):
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
        try:
            next(config.issue_source.issues_dir.iterdir(), None)
        except OSError:
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
    else:
        die("exactly one issue source/provider is required")

    if shutil.which("opencode") is None:
        die("opencode is not available on PATH")

    budgets = config.runtime.budgets
    validate_budget_float("max stage cost", budgets.max_stage_cost)
    validate_budget_float("max run cost", budgets.max_run_cost)
    validate_budget_float("token price per million", budgets.token_price_per_million)
    if (
        budgets.max_stage_cost is not None or budgets.max_run_cost is not None
    ) and budgets.token_price_per_million is None:
        die(
            "cost budgets require --token-price-per-million pricing",
            classification="invalid_config",
        )
    if config.runtime.worktree.cleanup and config.runtime.worktree.root_dir is None:
        die(
            "--cleanup-worktree requires --worktree-dir",
            classification="invalid_config",
        )
    if (
        config.runtime.dry_run_artifact_dir is not None
        and config.runtime.dry_run_artifact_dir.exists()
        and not config.runtime.dry_run_artifact_dir.is_dir()
    ):
        die(
            "--dry-run-artifact-dir must point to a directory path",
            classification="invalid_config",
        )
    try:
        build_redactor(config.runtime.redaction_patterns)
    except re.error as error:
        die(
            f"invalid redaction pattern: {error}",
            classification="invalid_config",
        )


def _run_configured_main(
    config: Config,
    *,
    observer: HarnessObserver,
    command_line_inputs: list[str] | None = None,
    cancellation_handle: BackendCancellationHandle | None = None,
) -> int:
    validate_runtime_issue_source_support(config)
    if command_line_inputs is None:
        command_line_inputs = list(sys.argv[1:])
    log_file = Path.cwd() / "jeeves.log"
    repository_root = git_repository_root(Path.cwd())
    resume_manifest = (
        load_resume_manifest(config.runtime.resume_manifest)
        if config.runtime.resume_manifest is not None
        else None
    )

    try:
        redactor = build_redactor(config.runtime.redaction_patterns)
        temp_dir_context = (
            nullcontext(resume_manifest.artifact_dir)
            if resume_manifest is not None
            else make_temp_dir(config.runtime.keep_temp)
        )
        with temp_dir_context as tmp_dir, LogWriter(log_file, redactor=redactor) as log:
            manifest = resume_manifest or RunManifest(
                tmp_dir,
                cwd=Path.cwd(),
                execution_cwd=Path.cwd(),
                command_line_inputs=command_line_inputs,
                repository_root=repository_root,
                worktree_path=config.runtime.worktree.root_dir,
                worktree_cleanup=config.runtime.worktree.cleanup,
                redactor=redactor,
            )
            manifest.set_redactor(redactor)
            if resume_manifest is None:
                manifest.record_issue_source_config(config.issue_source)
            issue_lifecycle = (
                _resume_issue_lifecycle(config, manifest)
                if resume_manifest is not None
                else None
            )
            if resume_manifest is None:
                manifest.record_budget_config(
                    budgets={
                        "max_stage_tokens": config.runtime.budgets.max_stage_tokens,
                        "max_run_tokens": config.runtime.budgets.max_run_tokens,
                        "max_stage_cost": config.runtime.budgets.max_stage_cost,
                        "max_run_cost": config.runtime.budgets.max_run_cost,
                        "token_price_per_million": (
                            config.runtime.budgets.token_price_per_million
                        ),
                    }
                )
                manifest.record_quality_gate_config(
                    commands=config.runtime.quality_gates,
                )
            resume_plan = None
            if resume_manifest is not None:
                try:
                    resume_plan = validate_resume_plan(config, manifest)
                except ResumeValidationError as error:
                    details = FailureDetails(
                        classification=error.classification,
                        message=error.detail,
                    )
                    manifest.mark_finished(
                        status="failed",
                        completed_iterations=manifest.completed_iterations,
                        failure_category=details.classification,
                        failure_message=details.message,
                    )
                    emit_top_level_failure_event(
                        observer=observer,
                        manifest=manifest,
                        log_path=log.path,
                        details=details,
                    )
                    emit_observer_event(
                        observer,
                        HarnessEvent(
                            event_type="session_finished",
                            timestamp=utc_timestamp(),
                            run_id=manifest.run_id,
                            status="failed",
                            failure_category=details.classification,
                            failure_message=details.message,
                            artifact_paths=(
                                manifest.path,
                                manifest.timeline_path,
                                log.path,
                            ),
                        ),
                    )
                    die(details.message, classification=details.classification)
                manifest.mark_running()
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="session_started",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="running",
                    artifact_paths=(manifest.path, manifest.timeline_path, log.path),
                ),
            )
            completed = 0
            try:
                with OpenCodeBackend(
                    config.runtime,
                    config.opencode,
                    log,
                    tmp_dir,
                    observer,
                ) as backend:
                    setattr(backend, "observer", observer)
                    if cancellation_handle is not None:
                        cancellation_handle.bind(backend)
                    try:
                        if (
                            cancellation_handle is not None
                            and cancellation_handle.requested
                        ):
                            raise KeyboardInterrupt

                        def interruption_is_teardown_caused() -> bool:
                            return bool(
                                cancellation_handle is not None
                                and cancellation_handle.requested
                            )

                        if issue_lifecycle is None:
                            completed = run_loop(
                                config,
                                log,
                                tmp_dir,
                                backend,
                                manifest,
                                resume_plan,
                                interruption_is_teardown_caused=(
                                    interruption_is_teardown_caused
                                ),
                            )
                        else:
                            completed = run_loop(
                                config,
                                log,
                                tmp_dir,
                                backend,
                                manifest,
                                resume_plan,
                                interruption_is_teardown_caused=(
                                    interruption_is_teardown_caused
                                ),
                                issue_lifecycle=issue_lifecycle,
                            )
                    finally:
                        if cancellation_handle is not None:
                            cancellation_handle.unbind(backend)
            except InterruptedRunError as error:
                manifest.mark_finished(
                    status="interrupted",
                    completed_iterations=completed,
                    failure_category="interrupted",
                    failure_message=error.message(),
                )
                log.line(
                    FailureDetails(
                        classification="interrupted",
                        message=error.message(),
                    ).log_message()
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="session_finished",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="interrupted",
                        failure_category="interrupted",
                        failure_message=error.message(),
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
                raise
            except KeyboardInterrupt as error:
                manifest.mark_finished(
                    status="interrupted",
                    completed_iterations=completed,
                    failure_category="interrupted",
                    failure_message="interrupted",
                )
                log.line(
                    FailureDetails(
                        classification="interrupted",
                        message="interrupted",
                    ).log_message()
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="interruption",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="interrupted",
                        failure_category="interrupted",
                        failure_message="interrupted",
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="session_finished",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="interrupted",
                        failure_category="interrupted",
                        failure_message="interrupted",
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
                raise InterruptedRunError(
                    teardown_caused=(
                        cancellation_handle is not None
                        and cancellation_handle.requested
                    )
                ) from error
            except JeevesExit as error:
                if cancellation_handle is not None and cancellation_handle.requested:
                    raise InterruptedRunError(teardown_caused=True) from error
                manifest.mark_finished(
                    status="failed",
                    completed_iterations=completed,
                    failure_category=error.details.classification,
                    failure_message=error.details.message,
                )
                emit_top_level_failure_event(
                    observer=observer,
                    manifest=manifest,
                    log_path=log.path,
                    details=error.details,
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="session_finished",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="failed",
                        failure_category=error.details.classification,
                        failure_message=error.details.message,
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                            *error.details.artifact_paths,
                        ),
                    ),
                )
                raise
            except Exception as error:
                if cancellation_handle is not None and cancellation_handle.requested:
                    raise InterruptedRunError(teardown_caused=True) from error
                details = FailureDetails(
                    classification="internal_error",
                    message=f"internal harness error: {error}",
                )
                manifest.mark_finished(
                    status="failed",
                    completed_iterations=completed,
                    failure_category=details.classification,
                    failure_message=details.message,
                )
                log.line(details.log_message())
                emit_top_level_failure_event(
                    observer=observer,
                    manifest=manifest,
                    log_path=log.path,
                    details=details,
                )
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="session_finished",
                        timestamp=utc_timestamp(),
                        run_id=manifest.run_id,
                        status="failed",
                        failure_category=details.classification,
                        failure_message=details.message,
                        artifact_paths=(
                            manifest.path,
                            manifest.timeline_path,
                            log.path,
                        ),
                    ),
                )
                die(details.message, classification=details.classification)
            except BaseException:
                manifest.mark_finished(status="failed", completed_iterations=completed)
                raise

            manifest.mark_finished(
                status="completed",
                completed_iterations=completed,
            )
            log.line(f"Completed iterations: {completed}")
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="session_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="completed",
                    artifact_paths=(manifest.path, manifest.timeline_path, log.path),
                ),
            )
    except BaseException:
        raise
    return 0


def main(
    argv: list[str] | None = None,
    *,
    observer: HarnessObserver = NO_OP_HARNESS_OBSERVER,
) -> int:
    config = parse_args(argv)
    try:
        validate_config(config)
        validate_runtime_issue_source_support(config)
        repository_root = git_repository_root(Path.cwd())
        display_mode = config.runtime.resolved_display_mode(
            stdout_isatty=sys.stdout.isatty()
        )
        if display_mode != "tui":
            _run_plain_startup_recovery_if_needed(
                config,
                repository_root=repository_root,
                observer=observer,
            )
        if config.runtime.dry_run:
            print_dry_run_plan(config)
            return 0

        command_line_inputs = list(sys.argv[1:] if argv is None else argv)

        if display_mode == "tui":
            try:
                return run_with_tui(
                    config,
                    observer=observer,
                    command_line_inputs=command_line_inputs,
                )
            except MissingTuiDependencyError:
                if config.runtime.display_mode != "auto":
                    die(
                        "Textual is required for TUI mode; install project "
                        "dependencies with 'poetry install' or run with --no-tui",
                        classification="missing_dependency",
                    )
                print(
                    "jeeves: Textual is not installed; falling back to plain output",
                    file=sys.stderr,
                )
                _run_plain_startup_recovery_if_needed(
                    config,
                    repository_root=repository_root,
                    observer=observer,
                )
        return _run_configured_main(
            config,
            observer=observer,
            command_line_inputs=command_line_inputs,
        )
    except InterruptedRunError as error:
        die(error.message(), classification="interrupted")
    except Exception as error:
        die(
            f"internal harness error: {error}",
            classification="internal_error",
        )
