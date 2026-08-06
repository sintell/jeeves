from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from jeeves_core.core.config import Config
from jeeves_core.core.observer import HarnessObserver
from jeeves_core.execution.agent.types import AgentBackend
from jeeves_core.execution.finalization import PostReviewAction
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.stages import StageState
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError


class ObserverIssueEventKwargs(TypedDict):
    issue_file: Path
    issue_work_context: IssueWorkContext
    original_issue_file: Path | None
    execution_issue_file: Path
    issue_title: str
    issue_heading: str
    provider_name: str | None
    provider_issue_id: str | None
    provider_issue_ref: str | None
    source_label: str | None
    workfile_path: Path | None


@dataclass(frozen=True)
class ObserverIssueContext:
    issue_file: Path
    issue_work_context: IssueWorkContext
    issue_title: str
    issue_heading: str
    original_issue_file: Path | None
    execution_issue_file: Path
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None

    def event_kwargs(self) -> ObserverIssueEventKwargs:
        return {
            "issue_file": self.issue_file,
            "issue_work_context": self.issue_work_context,
            "original_issue_file": self.original_issue_file,
            "execution_issue_file": self.execution_issue_file,
            "issue_title": self.issue_title,
            "issue_heading": self.issue_heading,
            "provider_name": self.provider_name,
            "provider_issue_id": self.provider_issue_id,
            "provider_issue_ref": self.provider_issue_ref,
            "source_label": self.source_label,
            "workfile_path": self.workfile_path,
        }


@dataclass(frozen=True)
class GitRuntimeContext:
    read_current_context: Callable[[Path | None], tuple[str, str]]
    resolve_repository_commit: Callable[[Path, str], str | None]
    current_branch: Callable[..., str]
    current_commit: Callable[..., str]
    current_repository_root: Callable[..., Path]
    invoke_reader: Callable[[Callable[..., str | Path], Path | None], str | Path]


@dataclass(frozen=True)
class ObserverRuntimeContext:
    observer: HarnessObserver
    interruption_is_teardown_caused: Callable[[], bool] | None = None
    emit_failure_event: Callable[..., None] | None = None
    emit_interruption_event: Callable[..., None] | None = None


@dataclass(frozen=True)
class IssueExecutionContext:
    iteration_number: int
    manifest: RunManifest
    issue_index: int
    issue: ObserverIssueContext


@dataclass(frozen=True)
class StageExecutionContext:
    config: Config
    log: LogWriter
    tmp_dir: Path
    backend: AgentBackend
    issue: IssueExecutionContext
    git: GitRuntimeContext
    runtime: ObserverRuntimeContext


@dataclass(frozen=True)
class SelectedIterationContext:
    stage: StageExecutionContext
    issue_text: str
    start_stage_index: int
    state_before_resume: StageState | None
    issue_lifecycle: IssueLifecycle | None
    post_review_action: PostReviewAction | None
    post_review_target_cycle: int | None
    provider_request_error_message: Callable[[Config, ProviderHttpError], str]
    stage_index_by_name: Callable[[str], int]
