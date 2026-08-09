from __future__ import annotations

import io
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from jeeves_core.core.config import ISSUE_SOURCE_POLL_SECONDS, Config, IssueSourceConfig
from jeeves_core.core.errors import JeevesExit, die
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    utc_timestamp,
)
from jeeves_core.core.terminal import (
    capture_current_thread_output,
    suppress_terminal_output,
)
from jeeves_core.execution.agent.opencode import OpenCodeBackend
from jeeves_core.execution.loop import (
    PLANNED_TASK_PREVIEW_LIMIT,
    InterruptedRunError,
    planned_task_observer_entries,
    preview_large_no_planning_risk,
    worktree_issue_actionable_filter,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.providers.http import ProviderHttpError
from jeeves_core.providers.selection import planned_issue_snapshot
from jeeves_core.ui.state import TuiSessionStateStore

from .startup_recovery import (
    StartupRecoveryEntry,
    StartupRecoveryObserver,
    load_startup_recovery_queue,
    stale_startup_issue_locks,
)

build_harness_app: Callable[..., Any] | None = None


class MissingTuiDependencyError(Exception):
    pass


def load_build_harness_app() -> Callable[..., Any]:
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
    planned_tasks: tuple[Any, ...],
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
            entry.parent_issue_id,
            entry.parent_issue_title,
            entry.atomic_task_id,
            entry.atomic_task_title,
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
        from jeeves_core.execution.loop import issue_lock_manager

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
        self,
        *,
        manifest: RunManifest | None = None,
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
        from jeeves_core.issues.local_provider import issue_source_description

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
    git_repository_root: Callable[[Path], Path],
    run_configured_main: Callable,
    load_resume_manifest: Callable[[Path], RunManifest],
    audit_startup_issue_locks: Callable,
) -> int:
    state_store = TuiSessionStateStore()
    resume_manifest = None
    startup_recoveries: tuple[StartupRecoveryEntry, ...] = ()
    if config.runtime.resume_manifest is None:
        repository_root = git_repository_root(Path.cwd())
        stale_locks = stale_startup_issue_locks(repository_root)
        recovery_queue = load_startup_recovery_queue(stale_locks)
        if recovery_queue.actionable_locks:
            audit_startup_issue_locks(repository_root, observer=observer)
        startup_recoveries = recovery_queue.recoveries
        if startup_recoveries:
            resume_manifest = startup_recoveries[0].manifest
            hydrate_tui_state_from_manifest(state_store, resume_manifest)
    if config.runtime.resume_manifest is not None:
        resume_manifest = load_resume_manifest(config.runtime.resume_manifest)
        hydrate_tui_state_from_manifest(state_store, resume_manifest)
    repository_root = git_repository_root(Path.cwd())
    risk = preview_large_no_planning_risk(
        config,
        repository_root=repository_root,
        manifest=resume_manifest,
    )
    if risk is not None:
        state_store.on_event(
            HarnessEvent(
                event_type="session_waiting",
                timestamp=utc_timestamp(),
                status="waiting",
                failure_category="risky_no_planning",
                message=risk.warning_message,
            )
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
                            run_id=state_store.state.run_id
                        )
                        for index, recovery in enumerate(startup_recoveries):
                            recovery_observer.set_active_index(index)
                            recovery_observer.emit_remaining_snapshot(
                                run_id=(
                                    state_store.state.run_id
                                    or recovery.manifest.run_id
                                )
                            )
                            run_configured_main(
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
                    worker_result.exit_code = run_configured_main(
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

    app_factory = load_build_harness_app()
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
