from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, cast

from jeeves_core.core.config import Config
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
)
from jeeves_core.core.reports import (
    ImplementationReport,
    ReviewReport,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.postconditions import (
    PostconditionResult,
    validate_implementation_postconditions,
    validate_review_postconditions,
)
from jeeves_core.execution.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


@dataclass(frozen=True)
class StageSpec:
    name: str
    prompt_builder: Callable[[Config, IssueWorkContext, str], str]
    expected_report_prefixes: tuple[str, ...]
    artifact_slug: str
    requires_issue_reload: bool
    report_parser: Callable[[str], object]
    report_validator: Callable[
        [object, str, str, str, Callable[[str], str | None]], None
    ]
    report_logger: Callable[[LogWriter, object], None]


StageState = Literal[
    "selected",
    "implementation_running",
    "implementation_done",
    "review_skipped",
    "review_running",
    "review_done",
    "failed",
    "interrupted",
]


VALID_STAGE_TRANSITIONS: dict[StageState | None, frozenset[StageState]] = {
    None: frozenset({"selected"}),
    "selected": frozenset({"implementation_running", "failed", "interrupted"}),
    "implementation_running": frozenset(
        {"implementation_done", "failed", "interrupted"}
    ),
    "implementation_done": frozenset(
        {"review_skipped", "review_running", "failed", "interrupted"}
    ),
    "review_skipped": frozenset({"failed", "interrupted"}),
    "review_running": frozenset({"review_done", "failed", "interrupted"}),
    "review_done": frozenset({"implementation_running", "failed", "interrupted"}),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


@dataclass
class IterationStateMachine:
    issue_title: str
    issue_heading: str
    issue_file: Path
    issue_work_context: IssueWorkContext
    original_issue_file: Path | None
    execution_issue_file: Path
    provider_name: str | None
    provider_issue_id: str | None
    provider_issue_ref: str | None
    source_label: str | None
    workfile_path: Path | None
    log: LogWriter
    manifest: RunManifest
    issue_index: int
    iteration_number: int
    observer: HarnessObserver
    state: StageState | None = None

    def transition(self, next_state: StageState, *, stage_name: str) -> None:
        allowed = VALID_STAGE_TRANSITIONS[self.state]
        if next_state not in allowed:
            raise RuntimeError(
                "internal harness error: invalid stage transition "
                f"from {self.state or '<start>'} to {next_state}"
            )

        timestamp = datetime.now(timezone.utc).isoformat()
        self.log.line(
            "State transition: "
            f"issue_title={self.issue_title!r} "
            f"issue_file={self.issue_file} "
            f"stage={stage_name} "
            f"timestamp={timestamp} "
            f"from={self.state or '<start>'} "
            f"to={next_state}"
        )
        self.state = next_state
        self.manifest.record_issue_state(self.issue_index, next_state)
        emit_observer_event(
            self.observer,
            HarnessEvent(
                event_type="issue_state_changed",
                timestamp=timestamp,
                run_id=self.manifest.run_id,
                iteration_number=self.iteration_number,
                issue_file=self.issue_file,
                issue_work_context=self.issue_work_context,
                original_issue_file=self.original_issue_file,
                execution_issue_file=self.execution_issue_file,
                issue_title=self.issue_title,
                issue_heading=self.issue_heading,
                provider_name=self.provider_name,
                provider_issue_id=self.provider_issue_id,
                provider_issue_ref=self.provider_issue_ref,
                source_label=self.source_label,
                workfile_path=self.workfile_path,
                stage_name=stage_name,
                status=next_state,
                artifact_paths=(self.manifest.path, self.manifest.timeline_path),
            ),
        )


def _string_issue_entry_field(
    issue_entry: dict[str, object], field_name: str
) -> str | None:
    value = issue_entry.get(field_name)
    return value if isinstance(value, str) and value else None


def _path_issue_entry_field(
    manifest: RunManifest, issue_entry: dict[str, object], field_name: str
) -> Path | None:
    value = issue_entry.get(field_name)
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return manifest.artifact_dir / path


def observer_issue_metadata(
    manifest: RunManifest, issue_index: int
) -> dict[str, str | Path | None]:
    issue_entry = manifest.selected_issues[issue_index]
    return {
        "provider_name": _string_issue_entry_field(issue_entry, "provider_name"),
        "provider_issue_id": _string_issue_entry_field(
            issue_entry, "provider_issue_id"
        ),
        "provider_issue_ref": _string_issue_entry_field(
            issue_entry, "provider_issue_ref"
        ),
        "source_label": _string_issue_entry_field(issue_entry, "source_label"),
        "workfile_path": _path_issue_entry_field(
            manifest, issue_entry, "workfile_path"
        ),
    }


def _build_implementation_stage_prompt(
    config: Config, issue_work_context: IssueWorkContext, issue_text: str
) -> str:
    return build_prompt(config.runtime.instruction_text, issue_work_context, issue_text)


def _build_review_stage_prompt(
    config: Config, issue_work_context: IssueWorkContext, issue_text: str
) -> str:
    del config
    return build_review_prompt(issue_work_context, issue_text)


def _validate_implementation_stage_report(
    report: object,
    issue_title: str,
    branch: str,
    commit: str,
    resolve_commit: Callable[[str], str | None],
) -> None:
    implementation_report = cast(ImplementationReport, report)
    validate_implementation_report(
        implementation_report,
        issue_title=issue_title,
        branch=branch,
        commit=commit,
        resolve_commit=resolve_commit,
    )


def _validate_review_stage_report(
    report: object,
    issue_title: str,
    branch: str,
    commit: str,
    resolve_commit: Callable[[str], str | None],
) -> None:
    del branch
    review_report = cast(ReviewReport, report)
    validate_review_report(
        review_report,
        issue_title=issue_title,
        commit=commit,
        resolve_commit=resolve_commit,
    )


def _log_implementation_stage_report(log: LogWriter, report: object) -> None:
    implementation_report = cast(ImplementationReport, report)
    log.line(f"Implementation issue title: {implementation_report.issue_title}")
    log.line(f"Implementation branch: {implementation_report.branch}")
    log.line(f"Implementation commit: {implementation_report.commit}")
    log.line(f"Implementation quality gates: {implementation_report.quality_gates}")
    log.line(f"Implementation assumptions: {implementation_report.assumptions}")
    log.line(f"Implementation follow-up: {implementation_report.follow_up}")


def _log_review_stage_report(log: LogWriter, report: object) -> None:
    review_report = cast(ReviewReport, report)
    log.line(f"Review issue title: {review_report.issue_title}")
    log.line(f"Review commit: {review_report.reviewed_commit}")
    log.line(f"Review findings: {review_report.findings}")
    log.line(f"Review notes: {review_report.review_notes}")


def log_postcondition_result(log: LogWriter, result: PostconditionResult) -> None:
    log.line(
        "Postcondition validation: "
        f"stage={result.stage} status={result.status} "
        f"category={result.category} message={result.message}"
    )


def record_postcondition_results(
    manifest: RunManifest,
    issue_index: int,
    results: list[PostconditionResult],
) -> None:
    for result in results:
        manifest.record_postcondition_result(
            issue_index,
            stage_name=result.stage,
            status=result.status,
            category=result.category,
            message=result.message,
        )


def validate_stage_postconditions(
    *,
    spec: StageSpec,
    parsed_report: object,
    issue_file: Path,
    issue_heading: str,
    issue_text: str,
    manifest: RunManifest,
    issue_index: int,
    current_git_branch: Callable[..., str],
    current_git_commit: Callable[..., str],
    invoke_git_reader: Callable[[Callable[..., str | Path], Path | None], str | Path],
) -> list[PostconditionResult]:
    if spec.name == "implementation":
        return validate_implementation_postconditions(
            cast(ImplementationReport, parsed_report),
            repository_root=manifest.execution_cwd,
            issue_file=issue_file,
            issue_heading=issue_heading,
            original_issue_text=issue_text,
            current_branch=cast(
                str,
                invoke_git_reader(current_git_branch, manifest.execution_cwd),
            ),
            head_commit=cast(
                str,
                invoke_git_reader(current_git_commit, manifest.execution_cwd),
            ),
        )

    if spec.name == "review":
        issue_entry = manifest.selected_issues[issue_index]
        implementation_commit = issue_entry.get("implementation_commit")
        return validate_review_postconditions(
            cast(ReviewReport, parsed_report),
            repository_root=manifest.execution_cwd,
            implementation_commit=(
                implementation_commit
                if isinstance(implementation_commit, str)
                else None
            ),
        )

    return []


def stage_specs() -> tuple[StageSpec, ...]:
    return (
        StageSpec(
            name="implementation",
            prompt_builder=_build_implementation_stage_prompt,
            expected_report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
            artifact_slug="implement",
            requires_issue_reload=False,
            report_parser=parse_implementation_report,
            report_validator=_validate_implementation_stage_report,
            report_logger=_log_implementation_stage_report,
        ),
        StageSpec(
            name="review",
            prompt_builder=_build_review_stage_prompt,
            expected_report_prefixes=REVIEW_REPORT_PREFIXES,
            artifact_slug="review",
            requires_issue_reload=True,
            report_parser=parse_review_report,
            report_validator=_validate_review_stage_report,
            report_logger=_log_review_stage_report,
        ),
    )


def build_stage_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    stage: str,
    suffix: str,
    *,
    attempt_number: int = 1,
) -> Path:
    name = f"iteration-{iteration_number:03d}-{stage}"
    if attempt_number > 1:
        name += f"-attempt-{attempt_number:02d}"
    return tmp_dir / f"{name}.{suffix}"


def running_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_running")


def completed_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_done")
