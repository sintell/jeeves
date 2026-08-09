from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol, cast

from jeeves_core.core.budgets import accumulated_usage
from jeeves_core.core.config import Config
from jeeves_core.core.errors import FailureDetails, die
from jeeves_core.core.observer import (
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
)
from jeeves_core.core.reports import (
    ImplementationReport,
    ReportParseError,
    ReportValidationError,
    ReviewReport,
    UsageTotals,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)
from jeeves_core.execution.agent.types import (
    AgentBackend,
    AgentRequest,
    AgentResult,
    LiveBudgetContext,
)
from jeeves_core.execution.commit_stage import (
    build_commit_prompt,
    commit_stage_input_payload,
    run_commit_stage,
)
from jeeves_core.execution.finalization import (
    finalize_issue_after_review,
    issue_cycle_exhaustion_message,
    issue_open_acceptance_count,
)
from jeeves_core.execution.git_safety import read_worktree_git_state
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.planning_mcp import (
    ManifestPlanningStateService,
    start_planning_mcp_runtime,
)
from jeeves_core.execution.postconditions import (
    PostconditionResult,
    validate_implementation_postconditions,
    validate_review_postconditions,
)
from jeeves_core.execution.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    PLANNING_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    _planning_risk_context,
    build_planning_prompt,
    build_prompt,
    build_review_prompt,
)
from jeeves_core.execution.quality_gates import run_quality_gates
from jeeves_core.issues.acceptance import AcceptanceCriterionRecord
from jeeves_core.issues.models import IssueLifecycle
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError

StageState = Literal[
    "selected",
    "planning_running",
    "planning_done",
    "implementation_running",
    "implementation_done",
    "quality_gates_running",
    "quality_gates_done",
    "review_skipped",
    "review_running",
    "review_done",
    "commit_running",
    "commit_done",
    "failed",
    "interrupted",
]

StageOutcomeKind = Literal[
    "completed",
    "failed",
    "interrupted",
    "skip",
    "branch",
    "retry",
]

ValidationGitState = Literal["pre_stage", "post_stage"]


VALID_STAGE_TRANSITIONS: dict[StageState | None, frozenset[StageState]] = {
    None: frozenset({"selected"}),
    "selected": frozenset(
        {"planning_running", "implementation_running", "failed", "interrupted"}
    ),
    "planning_running": frozenset({"planning_done", "failed", "interrupted"}),
    "planning_done": frozenset({"implementation_running", "failed", "interrupted"}),
    "implementation_running": frozenset(
        {"implementation_done", "failed", "interrupted"}
    ),
    "implementation_done": frozenset(
        {
            "quality_gates_running",
            "review_skipped",
            "review_running",
            "failed",
            "interrupted",
        }
    ),
    "quality_gates_running": frozenset({"quality_gates_done", "failed", "interrupted"}),
    "quality_gates_done": frozenset(
        {
            "implementation_running",
            "review_skipped",
            "review_running",
            "failed",
            "interrupted",
        }
    ),
    "review_skipped": frozenset({"failed", "interrupted"}),
    "review_running": frozenset({"review_done", "failed", "interrupted"}),
    "review_done": frozenset(
        {"implementation_running", "commit_running", "failed", "interrupted"}
    ),
    "commit_running": frozenset({"commit_done", "failed", "interrupted"}),
    "commit_done": frozenset({"implementation_running", "failed", "interrupted"}),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


@dataclass(frozen=True)
class StageRunContext:
    config: Config
    issue_work_context: IssueWorkContext
    issue_title: str
    issue_heading: str
    issue_file: Path
    issue_text: str
    manifest: RunManifest
    issue_index: int
    resolve_commit: Callable[[str], str | None]
    current_git_branch: Callable[..., str]
    current_git_commit: Callable[..., str]
    invoke_git_reader: Callable[[Callable[..., str | Path], Path | None], str | Path]
    pre_stage_branch: str
    pre_stage_commit: str
    post_stage_branch: str
    post_stage_commit: str
    recovery_context: StageRecoveryContext | None = None


@dataclass(frozen=True)
class StageRunResult:
    parsed_report: object
    canonical_commit: str | None = None


@dataclass(frozen=True)
class StageArtifactReference:
    name: str
    path: str


@dataclass(frozen=True)
class StageRecoveryContext:
    stage_name: str
    prior_status: str
    prior_attempt_number: int
    artifact_paths: tuple[StageArtifactReference, ...]
    base_git_branch: str | None
    base_git_commit: str | None
    current_git_branch: str | None
    current_git_commit: str | None
    diagnostic_lines: tuple[str, ...] = ()
    token_usage: dict[str, int] | None = None
    largest_tool_output_source: str | None = None


@dataclass(frozen=True)
class StageDispatchContext:
    config: Config
    log: LogWriter
    tmp_dir: Path
    issue_work_context: IssueWorkContext
    issue_title: str
    issue_heading: str
    issue_file: Path
    manifest: RunManifest
    issue_index: int
    iteration_number: int
    stage_name: str
    attempt_number: int
    output_file: Path
    observer: HarnessObserver
    recovery_context: StageRecoveryContext | None = None
    interruption_is_teardown_caused: Callable[[], bool] | None = None


@dataclass(frozen=True)
class StagePreparedRun:
    prompt: str
    expected_report_prefixes: tuple[str, ...]
    selected_model: str | None
    input_payload: dict[str, object]


@dataclass(frozen=True)
class StageOutcome:
    kind: StageOutcomeKind
    next_stage_name: str | None = None
    state: StageState | None = None
    transition_stage_name: str | None = None
    stop_pipeline: bool = False
    reload_issue_for_stage: str | None = None
    failure_category: str | None = None
    failure_message: str | None = None
    artifact_paths: tuple[Path, ...] = ()

    @classmethod
    def completed(cls) -> StageOutcome:
        return cls(kind="completed")

    @classmethod
    def terminal_completed(cls) -> StageOutcome:
        return cls(kind="completed", stop_pipeline=True)

    @classmethod
    def failed(
        cls,
        *,
        message: str,
        category: str = "stage_failed",
        transition_stage_name: str | None = None,
        artifact_paths: tuple[Path, ...] = (),
    ) -> StageOutcome:
        return cls(
            kind="failed",
            state="failed",
            transition_stage_name=transition_stage_name,
            stop_pipeline=True,
            failure_category=category,
            failure_message=message,
            artifact_paths=artifact_paths,
        )

    @classmethod
    def interrupted(
        cls, *, message: str, transition_stage_name: str | None = None
    ) -> StageOutcome:
        return cls(
            kind="interrupted",
            state="interrupted",
            transition_stage_name=transition_stage_name,
            stop_pipeline=True,
            failure_category="interrupted",
            failure_message=message,
        )

    @classmethod
    def skip(
        cls,
        *,
        state: StageState,
        transition_stage_name: str,
        stop_pipeline: bool = False,
    ) -> StageOutcome:
        return cls(
            kind="skip",
            state=state,
            transition_stage_name=transition_stage_name,
            stop_pipeline=stop_pipeline,
        )

    @classmethod
    def branch(
        cls, *, next_stage_name: str, reload_issue_for_stage: str | None = None
    ) -> StageOutcome:
        return cls(
            kind="branch",
            next_stage_name=next_stage_name,
            reload_issue_for_stage=reload_issue_for_stage,
        )

    @classmethod
    def retry(cls, *, stage_name: str) -> StageOutcome:
        return cls(kind="retry", next_stage_name=stage_name)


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
        self.manifest.record_issue_state(
            self.issue_index,
            next_state,
            stage_name=stage_name,
        )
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


@dataclass(frozen=True)
class StageCompletionContext:
    config: Config
    log: LogWriter
    manifest: RunManifest
    issue_index: int
    issue_title: str
    issue_heading: str
    issue_file: Path
    issue_work_context: IssueWorkContext
    stage_issue_text: str
    state_machine: IterationStateMachine
    lifecycle: IssueLifecycle
    provider_request_error_message: Callable[[Config, ProviderHttpError], str]


@dataclass(frozen=True)
class StageLoopContext:
    manifest: RunManifest
    issue_index: int


class StageRunner(Protocol):
    @property
    def kind(self) -> str: ...

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun: ...

    def execute(
        self,
        *,
        backend: AgentBackend,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult: ...

    def evaluate_report(
        self, report_text: str, context: StageRunContext
    ) -> StageRunResult: ...

    def report_logger(self, log: LogWriter, report: object) -> None: ...

    def postcondition_validator(
        self, context: StageRunContext, parsed_report: object
    ) -> list[PostconditionResult]: ...


@dataclass(frozen=True)
class ModelStageRunner:
    prompt_builder: Callable[[StageDispatchContext, str], str]
    expected_report_prefixes: tuple[str, ...]
    report_parser: Callable[[str], object]
    report_validator: Callable[
        [object, str, str, str, Callable[[str], str | None]], None
    ]
    report_logger_fn: Callable[[LogWriter, object], None]
    postcondition_validator_fn: Callable[
        [StageRunContext, object], list[PostconditionResult]
    ]
    validation_git_state: ValidationGitState
    canonical_commit_git_state: ValidationGitState | None = None
    kind: Literal["model"] = "model"

    def build_prompt(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> str:
        return self.prompt_builder(dispatch_context, issue_text)

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun:
        selected_model = dispatch_context.config.opencode.model_for_stage(
            dispatch_context.stage_name
        )
        return StagePreparedRun(
            prompt=self.build_prompt(
                dispatch_context,
                issue_text,
            ),
            expected_report_prefixes=self.expected_report_prefixes,
            selected_model=selected_model,
            input_payload={
                "attempt_number": dispatch_context.attempt_number,
                "cycle_number": dispatch_context.manifest.issue_current_cycle(
                    dispatch_context.issue_index
                ),
                "issue_file": str(dispatch_context.issue_file),
                "issue_heading": dispatch_context.issue_heading,
                "issue_title": dispatch_context.issue_title,
                "iteration_number": dispatch_context.iteration_number,
                "selected_model": selected_model,
                "stage_kind": self.kind,
                "stage_name": dispatch_context.stage_name,
            },
        )

    def execute(
        self,
        *,
        backend: AgentBackend,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult:
        return backend.run(
            AgentRequest(
                prompt=prepared_run.prompt,
                report_prefixes=prepared_run.expected_report_prefixes,
                output_file=dispatch_context.output_file,
                model=prepared_run.selected_model,
                cwd=dispatch_context.manifest.execution_cwd,
                timeline_event_recorder=(
                    lambda event_type, payload: (
                        dispatch_context.manifest.emit_timeline_event(
                            event_type=event_type,
                            payload=payload,
                            issue_index=dispatch_context.issue_index,
                            stage_name=dispatch_context.stage_name,
                        )
                    )
                ),
                observer=dispatch_context.observer,
                live_budget=LiveBudgetContext(
                    budgets=dispatch_context.config.runtime.budgets,
                    prior_run_usage=accumulated_usage(dispatch_context.manifest),
                    record_budget_check=(
                        lambda decision: dispatch_context.manifest.record_budget_check(
                            dispatch_context.issue_index, decision
                        )
                    ),
                    run_id=dispatch_context.manifest.run_id,
                    iteration_number=dispatch_context.iteration_number,
                    issue_file=dispatch_context.issue_file,
                    issue_title=dispatch_context.issue_title,
                    stage_name=dispatch_context.stage_name,
                ),
                server_context=(
                    "planning"
                    if dispatch_context.stage_name == "planning"
                    else "default"
                ),
            )
        )

    def report_logger(self, log: LogWriter, report: object) -> None:
        self.report_logger_fn(log, report)

    def postcondition_validator(
        self, context: StageRunContext, parsed_report: object
    ) -> list[PostconditionResult]:
        return self.postcondition_validator_fn(context, parsed_report)

    def evaluate_report(
        self, report_text: str, context: StageRunContext
    ) -> StageRunResult:
        parsed_report = self.report_parser(report_text)
        validation_branch, validation_commit = (
            (context.pre_stage_branch, context.pre_stage_commit)
            if self.validation_git_state == "pre_stage"
            else (context.post_stage_branch, context.post_stage_commit)
        )
        if isinstance(parsed_report, ReviewReport):
            issue_base_commit = context.manifest.issue_base_commit(context.issue_index)
            if isinstance(issue_base_commit, str) and issue_base_commit:
                validation_commit = issue_base_commit
        self.report_validator(
            parsed_report,
            context.issue_title,
            validation_branch,
            validation_commit,
            context.resolve_commit,
        )
        canonical_commit = None
        if self.canonical_commit_git_state is not None:
            canonical_commit = (
                context.pre_stage_commit
                if self.canonical_commit_git_state == "pre_stage"
                else context.post_stage_commit
            )
        return StageRunResult(
            parsed_report=parsed_report,
            canonical_commit=canonical_commit,
        )


@dataclass(frozen=True)
class PlanningStageRunner(ModelStageRunner):
    def execute(
        self,
        *,
        backend: AgentBackend,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult:
        issue_text = (
            dispatch_context.issue_work_context.execution_issue_text
            or dispatch_context.issue_work_context.selected_issue_text
            or dispatch_context.issue_work_context.editable_workfile.read_text(
                encoding="utf-8"
            )
        )
        set_planning_mcp_context = getattr(backend, "set_planning_mcp_context", None)
        set_planning_mcp_url = getattr(backend, "set_planning_mcp_url", None)
        if not callable(set_planning_mcp_context) and not callable(
            set_planning_mcp_url
        ):
            ManifestPlanningStateService(
                dispatch_context.manifest,
                dispatch_context.issue_index,
                issue_text,
            ).keep_single()
            report = (
                f"Planned issue: {dispatch_context.issue_title}\n"
                "Tasks: 1\n"
                "Decision: single"
            )
            dispatch_context.output_file.write_text(report + "\n", encoding="utf-8")
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(),
                elapsed_seconds=0.0,
            )
        if callable(set_planning_mcp_context):
            set_planning_mcp_context(
                dispatch_context.manifest,
                dispatch_context.issue_index,
                issue_text,
            )
            return super().execute(
                backend=backend,
                prepared_run=prepared_run,
                dispatch_context=dispatch_context,
            )
        assert callable(set_planning_mcp_url)
        with start_planning_mcp_runtime(
            dispatch_context.manifest,
            dispatch_context.issue_index,
            issue_text,
        ) as planning_runtime:
            set_planning_mcp_url(planning_runtime.url)
            try:
                return super().execute(
                    backend=backend,
                    prepared_run=prepared_run,
                    dispatch_context=dispatch_context,
                )
            finally:
                set_planning_mcp_url(None)

    def evaluate_report(
        self, report_text: str, context: StageRunContext
    ) -> StageRunResult:
        result = super().evaluate_report(report_text, context)
        group_entry = context.manifest.selected_issues[context.issue_index].get(
            "issue_group"
        )
        if not isinstance(group_entry, dict):
            raise ReportValidationError(
                "planning",
                "tasks",
                "persisted atomic tasks",
                "missing issue group",
            )
        group = context.manifest.issue_group_model(context.issue_index)
        planned = group_entry.get("planning_decision") in {"single", "split"}
        if not planned or not group.atomic_tasks:
            raise ReportValidationError(
                "planning",
                "tasks",
                "at least one persisted atomic task",
                "empty or unplanned",
            )
        if group_entry.get("planning_decision") == "single":
            planning_risk = _planning_risk_context(
                context.issue_text,
                recovery_context=context.recovery_context,
            )
            if planning_risk.level != "low":
                atomic_tasks = group_entry.get("atomic_tasks")
                rationale = ""
                if isinstance(atomic_tasks, list) and atomic_tasks:
                    first_task = atomic_tasks[0]
                    if isinstance(first_task, dict):
                        rationale = str(first_task.get("planning_rationale") or "")
                if not _planning_keep_single_rationale_is_convincing(
                    rationale=rationale,
                    risk_level=planning_risk.level,
                ):
                    raise ReportValidationError(
                        "planning",
                        "Decision",
                        "split unless keep_single rationale is convincingly low-risk",
                        (
                            f"single (risk={planning_risk.level}; "
                            f"rationale={rationale or 'missing'})"
                        ),
                    )
        planning_report = cast(dict[str, object], result.parsed_report)
        raw_task_count = str(planning_report.get("tasks") or "").strip()
        if int(raw_task_count) != len(group.atomic_tasks):
            raise ReportValidationError(
                "planning",
                "Tasks",
                str(len(group.atomic_tasks)),
                raw_task_count,
            )
        return result


_PLANNING_KEEP_SINGLE_LOW_RISK_PHRASES = (
    "already atomic",
    "already small",
    "small cohesive",
    "single cohesive",
    "one cohesive",
    "small slice",
    "narrow slice",
    "focused slice",
    "one task",
    "low risk",
    "low-risk",
)

_PLANNING_KEEP_SINGLE_STRUCTURAL_PHRASES = (
    "one criterion",
    "one acceptance criterion",
    "single file",
    "one file",
    "single surface",
    "one surface",
    "single concern",
    "one concern",
)


def _planning_keep_single_rationale_is_convincing(
    *, rationale: str, risk_level: str
) -> bool:
    normalized = " ".join(rationale.lower().split())
    if not normalized:
        return False
    low_risk_hits = sum(
        1 for phrase in _PLANNING_KEEP_SINGLE_LOW_RISK_PHRASES if phrase in normalized
    )
    structural_hits = sum(
        1
        for phrase in _PLANNING_KEEP_SINGLE_STRUCTURAL_PHRASES
        if phrase in normalized
    )
    if risk_level == "low":
        return True
    if risk_level == "elevated":
        return low_risk_hits >= 1 and structural_hits >= 1
    return low_risk_hits >= 1 and structural_hits >= 2


@dataclass(frozen=True)
class ProceduralStageRunner:
    input_payload_builder: Callable[[StageDispatchContext], dict[str, object]]
    execute_fn: Callable[[StageDispatchContext], str]
    prompt_builder: Callable[[StageDispatchContext, str], str] | None = None
    selected_model_stage_name: str | None = None
    kind: Literal["procedural"] = "procedural"

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun:
        return StagePreparedRun(
            prompt=(
                "Procedural stage run."
                if self.prompt_builder is None
                else self.prompt_builder(dispatch_context, issue_text)
            ),
            expected_report_prefixes=("Procedural stage completed",),
            selected_model=(
                None
                if self.selected_model_stage_name is None
                else dispatch_context.config.opencode.model_for_stage(
                    self.selected_model_stage_name
                )
            ),
            input_payload=self.input_payload_builder(dispatch_context),
        )

    def execute(
        self,
        *,
        backend: AgentBackend,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult:
        del backend, prepared_run
        report = self.execute_fn(dispatch_context)
        dispatch_context.output_file.write_text(report + "\n", encoding="utf-8")
        return AgentResult(
            returncode=0,
            report=report,
            usage=UsageTotals(),
            elapsed_seconds=0.0,
        )

    def evaluate_report(
        self, report_text: str, context: StageRunContext
    ) -> StageRunResult:
        del report_text, context
        return StageRunResult(parsed_report={})

    def report_logger(self, log: LogWriter, report: object) -> None:
        del log, report

    def postcondition_validator(
        self, context: StageRunContext, parsed_report: object
    ) -> list[PostconditionResult]:
        del context, parsed_report
        return []


@dataclass(frozen=True)
class PipelineStage:
    name: str
    artifact_slug: str
    runner: StageRunner
    running_state: StageState
    completed_state: StageState
    requires_issue_reload: bool = False
    before_run: Callable[[StageLoopContext], None] | None = None
    on_completed: Callable[[StageCompletionContext], StageOutcome] | None = None


@dataclass
class PipelineCursor:
    stages: tuple[PipelineStage, ...]
    stage_index: int = 0

    def remaining(self) -> tuple[PipelineStage, ...]:
        return self.stages[self.stage_index :]

    def jump_to(self, stage_name: str) -> None:
        for index, stage in enumerate(self.stages):
            if stage.name == stage_name:
                self.stage_index = index
                return
        raise KeyError(stage_name)

    def advance(self) -> None:
        self.stage_index += 1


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
    dispatch_context: StageDispatchContext, issue_text: str
) -> str:
    return build_prompt(
        dispatch_context.config.runtime.instruction_text,
        dispatch_context.issue_work_context,
        issue_text,
        recovery_context=dispatch_context.recovery_context,
    )


def _build_planning_stage_prompt(
    dispatch_context: StageDispatchContext, issue_text: str
) -> str:
    existing_tasks = ManifestPlanningStateService(
        dispatch_context.manifest,
        dispatch_context.issue_index,
        issue_text,
    ).list()
    return build_planning_prompt(
        dispatch_context.issue_work_context,
        issue_text,
        existing_tasks=existing_tasks,
        recovery_context=dispatch_context.recovery_context,
    )


def _build_review_stage_prompt(
    dispatch_context: StageDispatchContext, issue_text: str
) -> str:
    base_commit = dispatch_context.manifest.issue_base_commit(
        dispatch_context.issue_index
    )
    return build_review_prompt(
        dispatch_context.issue_work_context,
        issue_text,
        base_commit=base_commit or "",
        recorded_quality_gates=_review_quality_gate_summary_lines(
            dispatch_context.manifest, dispatch_context.issue_index
        ),
        recovery_context=dispatch_context.recovery_context,
    )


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
        resolve_commit=resolve_commit,
    )


def _parse_planning_report(report_text: str) -> dict[str, object]:
    values: dict[str, str] = {}
    for line in report_text.splitlines():
        label, separator, value = line.partition(":")
        if separator:
            values[label.strip()] = value.strip()
    for field_name in ("Planned issue", "Tasks", "Decision"):
        if not values.get(field_name):
            raise ReportParseError(stage="planning", field=field_name)
    return {
        "report": report_text,
        "planned_issue": values["Planned issue"],
        "tasks": values["Tasks"],
        "decision": values["Decision"],
    }


def _validate_planning_stage_report(
    report: object,
    issue_title: str,
    branch: str,
    commit: str,
    resolve_commit: Callable[[str], str | None],
) -> None:
    del issue_title, branch, commit, resolve_commit
    planning_report = cast(dict[str, object], report)
    raw_task_count = str(planning_report.get("tasks") or "").strip()
    try:
        task_count = int(raw_task_count)
    except ValueError as error:
        raise ReportValidationError(
            "planning",
            "Tasks",
            "positive integer",
            raw_task_count,
        ) from error
    if task_count < 1:
        raise ReportValidationError(
            "planning",
            "Tasks",
            "at least one task",
            raw_task_count,
        )
    decision = str(planning_report.get("decision") or "").strip()
    if decision not in {"single", "split"}:
        raise ReportValidationError(
            "planning",
            "Decision",
            "single or split",
            decision,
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
        base_commit=commit,
        resolve_commit=resolve_commit,
    )


def _log_implementation_stage_report(log: LogWriter, report: object) -> None:
    implementation_report = cast(ImplementationReport, report)
    log.line(f"Implementation issue title: {implementation_report.issue_title}")
    log.line(f"Implementation branch: {implementation_report.branch}")
    log.line(f"Implementation changed files: {implementation_report.changed_files}")
    log.line(f"Implementation quality gates: {implementation_report.quality_gates}")
    log.line(f"Implementation assumptions: {implementation_report.assumptions}")
    log.line(f"Implementation follow-up: {implementation_report.follow_up}")


def _log_planning_stage_report(log: LogWriter, report: object) -> None:
    del report
    log.line("Planning stage completed")


def _log_review_stage_report(log: LogWriter, report: object) -> None:
    review_report = cast(ReviewReport, report)
    log.line(f"Review issue title: {review_report.issue_title}")
    log.line(f"Review base commit: {review_report.base_commit}")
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
    *, stage: PipelineStage, context: StageRunContext, parsed_report: object
) -> list[PostconditionResult]:
    return stage.runner.postcondition_validator(context, parsed_report)


def _implementation_postconditions(
    context: StageRunContext, parsed_report: object
) -> list[PostconditionResult]:
    return validate_implementation_postconditions(
        cast(ImplementationReport, parsed_report),
        repository_root=context.manifest.execution_cwd,
        issue_file=context.issue_file,
        issue_heading=context.issue_heading,
        original_issue_text=context.issue_text,
        current_branch=cast(
            str,
            context.invoke_git_reader(
                context.current_git_branch, context.manifest.execution_cwd
            ),
        ),
    )


def _planning_postconditions(
    context: StageRunContext, parsed_report: object
) -> list[PostconditionResult]:
    del context, parsed_report
    return []


def _review_postconditions(
    context: StageRunContext, parsed_report: object
) -> list[PostconditionResult]:
    review_report = cast(ReviewReport, parsed_report)
    issue_entry = context.manifest.selected_issues[context.issue_index]
    base_commit = issue_entry.get("base_commit")
    return validate_review_postconditions(
        review_report,
        repository_root=context.manifest.execution_cwd,
        base_commit=base_commit if isinstance(base_commit, str) else None,
    )


def _manifest_recorded_path(manifest: RunManifest, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else manifest.artifact_dir / path


def _review_quality_gate_summary_lines(
    manifest: RunManifest, issue_index: int
) -> tuple[str, ...]:
    cycle_number = manifest.issue_current_cycle(issue_index)
    lines: list[str] = []
    for result in manifest.quality_gate_results(issue_index):
        if result.get("cycle_number", 1) != cycle_number:
            continue
        command = str(result.get("command") or "<unknown>")
        status = str(result.get("status") or "unknown")
        exit_code = result.get("exit_code")
        exit_text = str(exit_code) if isinstance(exit_code, int | float) else "unknown"
        elapsed_seconds = result.get("elapsed_time_seconds")
        elapsed_text = (
            f"{float(elapsed_seconds):.2f}s"
            if isinstance(elapsed_seconds, int | float)
            else "unknown"
        )
        artifact_bits: list[str] = []
        summary_path = result.get("summary_markdown_path")
        stdout_path = result.get("stdout_path")
        stderr_path = result.get("stderr_path")
        if isinstance(summary_path, str) and summary_path:
            artifact_bits.append(f"summary={summary_path}")
        if isinstance(stdout_path, str) and stdout_path:
            artifact_bits.append(f"stdout={stdout_path}")
        if isinstance(stderr_path, str) and stderr_path:
            artifact_bits.append(f"stderr={stderr_path}")
        artifacts_text = ", ".join(artifact_bits) if artifact_bits else "none"
        lines.append(
            f"`{command}` status={status} exit={exit_text} "
            f"elapsed={elapsed_text} artifacts={artifacts_text}"
        )
    return tuple(lines)


def _failed_quality_gate_result(
    manifest: RunManifest, issue_index: int, cycle_number: int
) -> dict[str, object] | None:
    for result in reversed(manifest.quality_gate_results(issue_index)):
        if (
            result.get("cycle_number", 1) == cycle_number
            and result.get("status") == "failed"
        ):
            return result
    return None


def _quality_gate_failure_message(result: dict[str, object]) -> str:
    command = str(result.get("command") or "<unknown>")
    exit_code = result.get("exit_code")
    return f"quality gate failed: {command} (exit {exit_code})"


def _quality_gate_failure_artifacts(
    manifest: RunManifest, issue_index: int, result: dict[str, object]
) -> tuple[Path, ...]:
    paths: list[Path] = []
    cycle_number_value = result.get("cycle_number", 1)
    cycle_number = (
        int(cycle_number_value)
        if isinstance(cycle_number_value, (int, float, str))
        else 1
    )
    stage_entry = manifest.latest_stage_entry_for_cycle(
        issue_index, "quality_gates", cycle_number
    )
    if isinstance(stage_entry, dict):
        artifacts = stage_entry.get("artifacts")
        if isinstance(artifacts, dict):
            feedback_path = _manifest_recorded_path(manifest, artifacts.get("feedback"))
            if feedback_path is not None:
                paths.append(feedback_path)
    for field_name in ("summary_markdown_path", "summary_json_path"):
        path = _manifest_recorded_path(manifest, result.get(field_name))
        if path is not None:
            paths.append(path)
    for field_name in ("stdout_path", "stderr_path"):
        path = _manifest_recorded_path(manifest, result.get(field_name))
        if path is not None:
            paths.append(path)
    return tuple(dict.fromkeys(paths))


def _completed_stage_parsed_report(
    manifest: RunManifest, issue_index: int, stage_name: str
) -> dict[str, object] | None:
    issue_entry = manifest.selected_issues[issue_index]
    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        return None
    for stage_entry in reversed(stages):
        if not isinstance(stage_entry, dict):
            continue
        if stage_entry.get("stage_name") != stage_name:
            continue
        if stage_entry.get("status") != "completed":
            continue
        parsed_report = stage_entry.get("parsed_report")
        if isinstance(parsed_report, dict):
            return cast(dict[str, object], parsed_report)
        return None
    return None


def _implementation_report_follow_up(
    manifest: RunManifest, issue_index: int
) -> str | None:
    parsed_report = _completed_stage_parsed_report(
        manifest, issue_index, "implementation"
    )
    if parsed_report is None:
        return None
    follow_up = parsed_report.get("follow_up")
    if not isinstance(follow_up, str):
        return None
    normalized = follow_up.strip()
    return normalized or None


def _follow_up_reports_blocker(follow_up: str | None) -> bool:
    if not follow_up:
        return False
    normalized = follow_up.strip().lower()
    if normalized in {"none", "n/a", "na"}:
        return False
    blocker_markers = (
        "blocked",
        "blocker",
        "waiting on",
        "cannot proceed",
        "can't proceed",
        "unable to proceed",
    )
    return any(marker in normalized for marker in blocker_markers)


def _open_implementation_acceptance_records(
    manifest: RunManifest, issue_index: int
) -> tuple[AcceptanceCriterionRecord, ...]:
    return tuple(
        record
        for record in manifest.issue_acceptance_records(issue_index)
        if record.state == "active"
        and record.kind == "implementation"
        and not record.checked
    )


def acceptance_preflight_failure_message(
    manifest: RunManifest, issue_index: int
) -> str | None:
    open_records = _open_implementation_acceptance_records(manifest, issue_index)
    if not open_records:
        return None
    if _follow_up_reports_blocker(
        _implementation_report_follow_up(manifest, issue_index)
    ):
        return None
    criteria_text = "; ".join(
        f"{record.id}: {record.text}" for record in open_records
    )
    return (
        "acceptance MCP state still has open implementation criteria before review: "
        f"{criteria_text}. Source of truth: acceptance MCP state via "
        "acceptance_list/acceptance_summary. Reconcile with acceptance tools or "
        "report blocker in implementation Follow-up before review."
    )


def _implementation_stage_outcome(context: StageCompletionContext) -> StageOutcome:
    del context
    return StageOutcome.completed()


def _planning_stage_outcome(context: StageCompletionContext) -> StageOutcome:
    del context
    return StageOutcome.completed()


def _run_quality_gates_stage(dispatch_context: StageDispatchContext) -> str:
    passed = run_quality_gates(
        config=dispatch_context.config,
        log=dispatch_context.log,
        tmp_dir=dispatch_context.tmp_dir,
        iteration_number=dispatch_context.iteration_number,
        issue_title=dispatch_context.issue_title,
        manifest=dispatch_context.manifest,
        issue_index=dispatch_context.issue_index,
        attempt_number=dispatch_context.attempt_number,
        interruption_is_teardown_caused=dispatch_context.interruption_is_teardown_caused,
    )
    commands = dispatch_context.config.runtime.quality_gates
    if not commands:
        return (
            "Procedural stage completed: quality_gates skipped (no commands configured)"
        )
    if not passed:
        return (
            "Procedural stage completed: quality_gates recorded implementation feedback"
        )
    return f"Procedural stage completed: quality_gates ran {len(commands)} command(s)"


def _quality_gates_stage_outcome(context: StageCompletionContext) -> StageOutcome:
    failed_result = _failed_quality_gate_result(
        context.manifest,
        context.issue_index,
        context.manifest.issue_current_cycle(context.issue_index),
    )
    if failed_result is None:
        acceptance_preflight_message = acceptance_preflight_failure_message(
            context.manifest, context.issue_index
        )
        if acceptance_preflight_message is not None:
            context.log.line(
                "Acceptance preflight blocked review: "
                f"{acceptance_preflight_message}"
            )
            return StageOutcome.failed(
                message=acceptance_preflight_message,
                category="acceptance_state_incomplete_before_review",
                transition_stage_name="quality_gates",
            )
        return StageOutcome.completed()
    message = _quality_gate_failure_message(failed_result)
    artifact_paths = _quality_gate_failure_artifacts(
        context.manifest, context.issue_index, failed_result
    )
    current_cycle = context.manifest.issue_current_cycle(context.issue_index)
    max_issue_cycles = context.manifest.issue_max_cycles(context.issue_index)
    if current_cycle >= max_issue_cycles:
        context.log.line(
            FailureDetails(
                classification="validation_failed",
                message=message,
                issue_title=context.issue_title,
                stage="quality_gates",
                artifact_paths=artifact_paths,
            ).log_message()
        )
        return StageOutcome.failed(
            message=message,
            category="validation_failed",
            transition_stage_name="quality_gates",
            artifact_paths=artifact_paths,
        )

    next_cycle = context.manifest.advance_issue_cycle(context.issue_index)
    context.log.line(
        "Quality gate failed; returning feedback to implementation cycle "
        f"{next_cycle}/{max_issue_cycles}: {message}"
    )
    return StageOutcome.branch(
        next_stage_name="implementation",
        reload_issue_for_stage="implementation",
    )


def _review_stage_outcome(context: StageCompletionContext) -> StageOutcome:
    manifest = context.manifest
    issue_index = context.issue_index
    open_count = issue_open_acceptance_count(manifest, issue_index)
    current_cycle = manifest.issue_current_cycle(issue_index)
    max_issue_cycles = manifest.issue_max_cycles(issue_index)
    if open_count == 0:
        return StageOutcome.completed()
    if current_cycle >= max_issue_cycles:
        die(
            issue_cycle_exhaustion_message(
                issue_title=context.issue_title,
                cycle_number=current_cycle,
                max_issue_cycles=max_issue_cycles,
                open_count=open_count,
            ),
            classification="issue_cycle_limit_reached",
            issue_title=context.issue_title,
            stage="review",
        )
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=current_cycle + 1,
    )
    next_cycle = manifest.advance_issue_cycle(issue_index)
    context.log.line(
        "Acceptance criteria still open after review; continuing with cycle "
        f"{next_cycle}/{max_issue_cycles}"
    )
    return StageOutcome.branch(
        next_stage_name="implementation",
        reload_issue_for_stage="implementation",
    )


def _commit_stage_outcome(context: StageCompletionContext) -> StageOutcome:
    if context.manifest.has_next_atomic_task(context.issue_index):
        git_state = read_worktree_git_state(
            context.manifest.repository_root,
            context.manifest.execution_cwd,
        )
        next_task_title = context.manifest.advance_to_next_atomic_task(
            context.issue_index,
            selected_branch=git_state.branch,
            selected_commit=git_state.commit,
            base_branch=git_state.branch,
            base_commit=git_state.commit,
            base_worktree_status=git_state.status_entries,
        )
        context.log.line(
            f"Atomic task committed; continuing with next task {next_task_title!r}"
        )
        return StageOutcome.branch(next_stage_name="implementation")

    parent_issue_file = context.issue_file
    parent_issue_text = context.stage_issue_text
    issue_group = context.manifest.selected_issues[context.issue_index].get(
        "issue_group"
    )
    if isinstance(issue_group, dict):
        parent_issue_file_value = issue_group.get("parent_issue_file")
        if isinstance(parent_issue_file_value, str) and parent_issue_file_value:
            candidate = Path(parent_issue_file_value)
            parent_issue_file = (
                candidate
                if candidate.is_absolute()
                else context.manifest.artifact_dir / candidate
            )
            if parent_issue_file.exists():
                parent_issue_text = parent_issue_file.read_text(encoding="utf-8")
    finalize_issue_after_review(
        config=context.config,
        log=context.log,
        manifest=context.manifest,
        issue_index=context.issue_index,
        issue_title=context.issue_title,
        issue_file=parent_issue_file,
        stage_issue_text=parent_issue_text,
        lifecycle=context.lifecycle,
        provider_request_error_message=context.provider_request_error_message,
    )
    return StageOutcome.completed()


def _implementation_stage_before_run(context: StageLoopContext) -> None:
    if (
        context.manifest.issue_post_review_action(context.issue_index)
        == "advance_cycle"
    ):
        context.manifest.clear_post_review_action(context.issue_index)


def _planning_stage() -> PipelineStage:
    return PipelineStage(
            name="planning",
            artifact_slug="planning",
            runner=PlanningStageRunner(
                prompt_builder=_build_planning_stage_prompt,
                expected_report_prefixes=PLANNING_REPORT_PREFIXES,
                report_parser=_parse_planning_report,
                report_validator=_validate_planning_stage_report,
                report_logger_fn=_log_planning_stage_report,
                postcondition_validator_fn=_planning_postconditions,
                validation_git_state="pre_stage",
            ),
            running_state="planning_running",
            completed_state="planning_done",
            on_completed=_planning_stage_outcome,
    )


def pipeline_stages(*, include_planning: bool = False) -> tuple[PipelineStage, ...]:
    stages = (
        PipelineStage(
            name="implementation",
            artifact_slug="implement",
            runner=ModelStageRunner(
                prompt_builder=_build_implementation_stage_prompt,
                expected_report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
                report_parser=parse_implementation_report,
                report_validator=_validate_implementation_stage_report,
                report_logger_fn=_log_implementation_stage_report,
                postcondition_validator_fn=_implementation_postconditions,
                validation_git_state="post_stage",
            ),
            running_state="implementation_running",
            completed_state="implementation_done",
            before_run=_implementation_stage_before_run,
            on_completed=_implementation_stage_outcome,
        ),
        PipelineStage(
            name="quality_gates",
            artifact_slug="quality-gates",
            runner=ProceduralStageRunner(
                input_payload_builder=lambda dispatch_context: {
                    "attempt_number": dispatch_context.attempt_number,
                    "commands": list(dispatch_context.config.runtime.quality_gates),
                    "cycle_number": dispatch_context.manifest.issue_current_cycle(
                        dispatch_context.issue_index
                    ),
                    "issue_file": str(dispatch_context.issue_file),
                    "issue_heading": dispatch_context.issue_heading,
                    "issue_title": dispatch_context.issue_title,
                    "iteration_number": dispatch_context.iteration_number,
                    "stage_kind": "procedural",
                    "stage_name": dispatch_context.stage_name,
                },
                execute_fn=_run_quality_gates_stage,
            ),
            running_state="quality_gates_running",
            completed_state="quality_gates_done",
            on_completed=_quality_gates_stage_outcome,
        ),
        PipelineStage(
            name="review",
            artifact_slug="review",
            runner=ModelStageRunner(
                prompt_builder=_build_review_stage_prompt,
                expected_report_prefixes=REVIEW_REPORT_PREFIXES,
                report_parser=parse_review_report,
                report_validator=_validate_review_stage_report,
                report_logger_fn=_log_review_stage_report,
                postcondition_validator_fn=_review_postconditions,
                validation_git_state="pre_stage",
            ),
            running_state="review_running",
            completed_state="review_done",
            requires_issue_reload=True,
            on_completed=_review_stage_outcome,
        ),
        PipelineStage(
            name="commit",
            artifact_slug="commit",
            runner=ProceduralStageRunner(
                input_payload_builder=commit_stage_input_payload,
                execute_fn=run_commit_stage,
                prompt_builder=build_commit_prompt,
                selected_model_stage_name="commit_message",
            ),
            running_state="commit_running",
            completed_state="commit_done",
            on_completed=_commit_stage_outcome,
        ),
    )
    if include_planning:
        return (_planning_stage(), *stages)
    return stages


def pipeline_stage_index_by_name(stage_name: str) -> int:
    for index, stage in enumerate(
        pipeline_stages(include_planning=stage_name == "planning")
    ):
        if stage.name == stage_name:
            return index
    raise KeyError(stage_name)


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
