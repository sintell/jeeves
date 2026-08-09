from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

import jeeves_core.execution.loop as loop_module
from jeeves_core.core.config import (
    BudgetConfig,
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.errors import FailureDetails, JeevesExit
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER, HarnessEvent
from jeeves_core.core.reports import UsageTotals, parse_implementation_report
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.issue_work import local_issue_work_context
from jeeves_core.execution.iteration import _stages_for_backend
from jeeves_core.execution.loop import run_iteration
from jeeves_core.execution.postconditions import PostconditionResult
from jeeves_core.execution.quality_gates import InterruptedRunError
from jeeves_core.execution.stages import (
    PipelineStage,
    StageDispatchContext,
    StageLoopContext,
    StageOutcome,
    StagePreparedRun,
    StageRunContext,
    StageRunResult,
    acceptance_preflight_failure_message,
    pipeline_stages,
)
from jeeves_core.issues.acceptance import AcceptanceCriterionRecord
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def make_config(issue_file: Path) -> Config:
    return Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            debug=False,
            keep_temp=False,
            resume_manifest=None,
            budgets=BudgetConfig(),
            quality_gates=(),
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


class CapturingBackend:
    def __init__(self, result: AgentResult) -> None:
        self.requests: list[AgentRequest] = []
        self.result = result

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        return self.result


class CollectingObserver:
    def __init__(self) -> None:
        self.events: list[HarnessEvent] = []

    def on_event(self, event: HarnessEvent) -> None:
        self.events.append(event)


class PlanningCapableBackend:
    def set_planning_mcp_url(self, _planning_mcp_url: str | None) -> None:
        return None


def prepare_acceptance_preflight_manifest(
    tmp_path: Path,
    *,
    acceptance_records: tuple[AcceptanceCriterionRecord, ...],
    follow_up: str = "none",
) -> tuple[RunManifest, int]:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    issue_file = tmp_path / "153-issue.md"
    issue_file.write_text(
        "# Issue 153: Acceptance preflight\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Acceptance preflight",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-153-acceptance-preflight",
        selected_commit="abc123",
    )
    manifest.replace_issue_acceptance_records(issue_index, acceptance_records)
    prompt = tmp_path / "implementation.prompt"
    output = tmp_path / "implementation.output"
    prompt.write_text("prompt", encoding="utf-8")
    output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt,
        raw_output=output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Acceptance preflight",
                    "Branch: issue-153-acceptance-preflight",
                    "Changed files: docs/issues/"
                    "153-add-acceptance-completion-preflight-before-review.md",
                    "Quality gates: none",
                    "Assumptions: none",
                    f"Follow-up: {follow_up}",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    return manifest, issue_index


def test_runtime_no_planning_skips_planning_stage(tmp_path: Path) -> None:
    issue_file = tmp_path / "126-issue.md"
    issue_file.write_text("# Issue 126: No planning\n", encoding="utf-8")
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(iterations=1, planning_enabled=False),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    stage_names = [
        stage.name for stage in _stages_for_backend(config, PlanningCapableBackend())
    ]

    assert stage_names == [
        "implementation",
        "quality_gates",
        "review",
        "commit",
    ]


def test_acceptance_preflight_blocks_open_implementation_criteria(
    tmp_path: Path,
) -> None:
    manifest, issue_index = prepare_acceptance_preflight_manifest(
        tmp_path,
        acceptance_records=(
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="Implementation criterion still open",
                checked=False,
                kind="implementation",
                origin="model_update",
            ),
        ),
    )

    message = acceptance_preflight_failure_message(manifest, issue_index)

    assert message is not None
    assert "ac-0001: Implementation criterion still open" in message
    assert (
        "Source of truth: acceptance MCP state via "
        "acceptance_list/acceptance_summary" in message
    )


def test_acceptance_preflight_allows_all_complete_path(tmp_path: Path) -> None:
    manifest, issue_index = prepare_acceptance_preflight_manifest(
        tmp_path,
        acceptance_records=(
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="Implementation criterion complete",
                checked=True,
                kind="implementation",
                origin="model_update",
            ),
        ),
    )

    assert acceptance_preflight_failure_message(manifest, issue_index) is None


def test_acceptance_preflight_ignores_open_review_notes(tmp_path: Path) -> None:
    manifest, issue_index = prepare_acceptance_preflight_manifest(
        tmp_path,
        acceptance_records=(
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="[Review note] Fix review finding",
                checked=False,
                kind="review_note",
                origin="model_update",
            ),
        ),
    )

    assert acceptance_preflight_failure_message(manifest, issue_index) is None


def test_acceptance_preflight_allows_blocked_follow_up(tmp_path: Path) -> None:
    manifest, issue_index = prepare_acceptance_preflight_manifest(
        tmp_path,
        acceptance_records=(
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="Implementation criterion still open",
                checked=False,
                kind="implementation",
                origin="model_update",
            ),
        ),
        follow_up="blocked on missing API credentials",
    )

    assert acceptance_preflight_failure_message(manifest, issue_index) is None


def test_model_stage_runner_prepares_and_executes_request(tmp_path: Path) -> None:
    issue_file = tmp_path / "125-issue.md"
    issue_file.write_text(
        "# Issue 125: Generic stages\n- **Status**: Open\n",
        encoding="utf-8",
    )
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    manifest.selected_issues.append({"current_issue_cycle": 2, "stages": []})
    stage = next(stage for stage in pipeline_stages() if stage.name == "implementation")
    dispatch_context = StageDispatchContext(
        config=make_config(issue_file),
        log=LogWriter(tmp_path / "dispatch.log"),
        tmp_dir=tmp_path,
        issue_work_context=local_issue_work_context(issue_file),
        issue_title="Generic stages",
        issue_heading="# Issue 125: Generic stages",
        issue_file=issue_file,
        manifest=manifest,
        issue_index=0,
        iteration_number=3,
        stage_name=stage.name,
        attempt_number=4,
        output_file=tmp_path / "implementation.output",
        observer=NO_OP_HARNESS_OBSERVER,
    )

    prepared_run = stage.runner.prepare_run(
        dispatch_context,
        issue_file.read_text(encoding="utf-8"),
    )

    assert prepared_run.selected_model == "openai/gpt-5.4"
    assert prepared_run.expected_report_prefixes
    assert prepared_run.input_payload["stage_kind"] == "model"
    assert prepared_run.input_payload["stage_name"] == "implementation"
    assert prepared_run.input_payload["cycle_number"] == 2

    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report=prepared_run.expected_report_prefixes[0],
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )

    result = stage.runner.execute(
        backend=backend,
        prepared_run=prepared_run,
        dispatch_context=dispatch_context,
    )

    assert result.report == prepared_run.expected_report_prefixes[0]
    assert len(backend.requests) == 1
    request = backend.requests[0]
    assert request.prompt == prepared_run.prompt
    assert request.model == "openai/gpt-5.4"
    assert request.output_file == dispatch_context.output_file


def test_implementation_stage_before_run_clears_cycle_advance(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    manifest.selected_issues.append(
        {
            "issue_title": "Generic stages",
            "iteration_number": 1,
            "post_review_action": "advance_cycle",
            "post_review_target_cycle": 2,
            "stages": [],
        }
    )

    stage = next(stage for stage in pipeline_stages() if stage.name == "implementation")
    assert stage.before_run is not None

    stage.before_run(StageLoopContext(manifest=manifest, issue_index=0))

    assert manifest.issue_post_review_action(0) is None
    assert manifest.issue_post_review_target_cycle(0) is None


@dataclass(frozen=True)
class StubRunner:
    kind: str = "stub"

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun:
        del dispatch_context, issue_text
        return StagePreparedRun(
            prompt="stub prompt",
            expected_report_prefixes=("stub",),
            selected_model=None,
            input_payload={"stage_kind": self.kind, "stage_name": "implementation"},
        )

    def execute(self, **_: object) -> AgentResult:
        return AgentResult(
            returncode=0,
            report="stub",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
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
class ModelStubRunner:
    output_lines: tuple[str, ...]
    kind: str = "model"

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun:
        del issue_text
        return StagePreparedRun(
            prompt="stub prompt",
            expected_report_prefixes=("stub",),
            selected_model=dispatch_context.config.opencode.model,
            input_payload={
                "stage_kind": self.kind,
                "stage_name": dispatch_context.stage_name,
            },
        )

    def execute(
        self,
        *,
        backend: object,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult:
        del backend, prepared_run
        dispatch_context.output_file.write_text(
            "".join(self.output_lines), encoding="utf-8"
        )
        return AgentResult(
            returncode=0,
            report="stub",
            usage=UsageTotals(
                input_tokens=11,
                output_tokens=7,
                reasoning_tokens=5,
                total_tokens=23,
                cache_write_tokens=3,
                cache_read_tokens=2,
            ),
            elapsed_seconds=0.1,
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
class LiveBudgetExitRunner:
    kind: str = "model"

    def prepare_run(
        self, dispatch_context: StageDispatchContext, issue_text: str
    ) -> StagePreparedRun:
        del issue_text
        return StagePreparedRun(
            prompt="stub prompt",
            expected_report_prefixes=("stub",),
            selected_model=dispatch_context.config.opencode.model,
            input_payload={
                "stage_kind": self.kind,
                "stage_name": dispatch_context.stage_name,
            },
        )

    def execute(
        self,
        *,
        backend: object,
        prepared_run: StagePreparedRun,
        dispatch_context: StageDispatchContext,
    ) -> AgentResult:
        del backend, prepared_run
        dispatch_context.output_file.write_text(
            '{"type":"step_finish","part":{"reason":"done","tokens":{"total":23}}}\n',
            encoding="utf-8",
        )
        raise JeevesExit(
            FailureDetails(
                classification="budget_exceeded",
                message="stage token budget exceeded live",
                stage=dispatch_context.stage_name,
                artifact_paths=(dispatch_context.output_file,),
                backend_usage=UsageTotals(total_tokens=23),
                backend_returncode=130,
                elapsed_seconds=0.1,
            )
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


def test_run_iteration_supports_failed_stage_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "125-issue.md"
    issue_text = "# Issue 125: Generic stages\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest_dir = tmp_path / "artifacts"
    manifest_dir.mkdir()
    manifest = RunManifest(manifest_dir, cwd=tmp_path, command_line_inputs=[])
    config = make_config(issue_file)
    observer = CollectingObserver()
    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report="unused",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )
    stage = PipelineStage(
        name="implementation",
        artifact_slug="implement",
        runner=StubRunner(),
        running_state="implementation_running",
        completed_state="implementation_done",
        on_completed=lambda _context: StageOutcome.failed(
            message="stage failed cleanly"
        ),
    )
    monkeypatch.setattr(loop_module, "pipeline_stages", lambda: (stage,))
    monkeypatch.setattr(loop_module, "current_git_branch", lambda cwd=None: "issue-125")
    monkeypatch.setattr(loop_module, "current_git_commit", lambda cwd=None: "abc123")

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as excinfo:
            run_iteration(
                config,
                log,
                manifest_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest=manifest,
                issue_work_context=local_issue_work_context(issue_file),
                observer=observer,
            )

    assert excinfo.value.details.classification == "stage_failed"
    assert excinfo.value.details.message == "stage failed cleanly"
    assert manifest.selected_issues[0]["current_state"] == "failed"
    failed_stage = cast(
        list[dict[str, object]], manifest.selected_issues[0]["stages"]
    )[0]
    assert failed_stage["status"] == "failed"
    assert failed_stage["failure_message"] == (
        "stage failed cleanly"
    )
    finished_event = next(
        event
        for event in observer.events
        if event.event_type == "stage_finished" and event.stage_name == "implementation"
    )
    assert finished_event.status == "failed"
    assert finished_event.failure_message == "stage failed cleanly"


def test_run_iteration_logs_model_stage_usage_diagnostics_and_records_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "146-issue.md"
    issue_text = "# Issue 146: Usage diagnostics\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest_dir = tmp_path / "artifacts"
    manifest_dir.mkdir()
    manifest = RunManifest(manifest_dir, cwd=tmp_path, command_line_inputs=[])
    config = make_config(issue_file)
    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report="unused",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )
    stage = PipelineStage(
        name="implementation",
        artifact_slug="implement",
        runner=ModelStubRunner(
            output_lines=(
                (
                    '{"type":"tool_use","part":{"type":"tool","tool":"bash",'
                    '"title":"git status","state":{"status":"completed",'
                    '"output":"ok"}}}\n'
                ),
                (
                    '{"type":"tool_use","part":{"type":"tool","tool":"read",'
                    '"state":{"status":"completed","output":"1234567890"}}}\n'
                ),
                (
                    '{"type":"step_finish","part":{"reason":"done","tokens":'
                    '{"input":11,"output":7,"reasoning":5,"total":23,'
                    '"cache":{"write":3,"read":2}}}}\n'
                ),
            )
        ),
        running_state="implementation_running",
        completed_state="implementation_done",
        on_completed=lambda _context: StageOutcome.terminal_completed(),
    )
    monkeypatch.setattr(loop_module, "pipeline_stages", lambda: (stage,))
    monkeypatch.setattr(loop_module, "current_git_branch", lambda cwd=None: "issue-146")
    monkeypatch.setattr(loop_module, "current_git_commit", lambda cwd=None: "abc123")

    log_path = tmp_path / "jeeves.log"
    with LogWriter(log_path) as log:
        run_iteration(
            config,
            log,
            manifest_dir,
            backend,
            1,
            issue_file,
            issue_text,
            manifest=manifest,
            issue_work_context=local_issue_work_context(issue_file),
            observer=NO_OP_HARNESS_OBSERVER,
        )

    stage_entry = cast(
        list[dict[str, object]], manifest.selected_issues[0]["stages"]
    )[0]
    artifacts = cast(dict[str, str], stage_entry["artifacts"])
    assert "usage_summary_json" in artifacts
    assert "usage_summary_md" in artifacts
    summary_path = manifest_dir / artifacts["usage_summary_json"]
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["total_steps"] == 1
    assert summary["total_tokens"] == 23
    assert summary["tool_counts"] == {"bash": 1, "read": 1}
    assert summary["largest_tool_output_source"] == "read"
    assert "Implementation usage diagnostics:" in log_path.read_text(encoding="utf-8")
    assert "largest_tool_output=read" in log_path.read_text(encoding="utf-8")


def test_run_iteration_records_live_budget_failure_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "147-issue.md"
    issue_text = "# Issue 147: Live budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest_dir = tmp_path / "artifacts"
    manifest_dir.mkdir()
    manifest = RunManifest(manifest_dir, cwd=tmp_path, command_line_inputs=[])
    config = make_config(issue_file)
    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report="unused",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )
    stage = PipelineStage(
        name="implementation",
        artifact_slug="implement",
        runner=LiveBudgetExitRunner(),
        running_state="implementation_running",
        completed_state="implementation_done",
        on_completed=lambda _context: StageOutcome.terminal_completed(),
    )
    monkeypatch.setattr(loop_module, "pipeline_stages", lambda: (stage,))
    monkeypatch.setattr(loop_module, "current_git_branch", lambda cwd=None: "issue-147")
    monkeypatch.setattr(loop_module, "current_git_commit", lambda cwd=None: "abc123")

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as excinfo:
            run_iteration(
                config,
                log,
                manifest_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest=manifest,
                issue_work_context=local_issue_work_context(issue_file),
                observer=NO_OP_HARNESS_OBSERVER,
            )

    assert excinfo.value.details.classification == "budget_exceeded"
    stage_entry = cast(
        list[dict[str, object]], manifest.selected_issues[0]["stages"]
    )[0]
    assert stage_entry["status"] == "failed"
    assert stage_entry["failure_category"] == "budget_exceeded"
    assert cast(dict[str, object], stage_entry["token_usage"])["total_tokens"] == 23
    artifacts = cast(dict[str, str], stage_entry["artifacts"])
    for artifact_name in (
        "prompt",
        "output",
        "recovery",
        "usage_summary_json",
        "result",
    ):
        assert artifact_name in artifacts
        assert (manifest_dir / artifacts[artifact_name]).exists()


def test_run_iteration_supports_interrupted_stage_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "125-issue.md"
    issue_text = "# Issue 125: Generic stages\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest_dir = tmp_path / "artifacts"
    manifest_dir.mkdir()
    manifest = RunManifest(manifest_dir, cwd=tmp_path, command_line_inputs=[])
    config = make_config(issue_file)
    observer = CollectingObserver()
    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report="unused",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )
    stage = PipelineStage(
        name="implementation",
        artifact_slug="implement",
        runner=StubRunner(),
        running_state="implementation_running",
        completed_state="implementation_done",
        on_completed=lambda _context: StageOutcome.interrupted(
            message="implementation interrupted cleanly"
        ),
    )
    monkeypatch.setattr(loop_module, "pipeline_stages", lambda: (stage,))
    monkeypatch.setattr(loop_module, "current_git_branch", lambda cwd=None: "issue-125")
    monkeypatch.setattr(loop_module, "current_git_commit", lambda cwd=None: "abc123")

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                manifest_dir,
                backend,
                1,
                issue_file,
                issue_text,
                manifest=manifest,
                issue_work_context=local_issue_work_context(issue_file),
                observer=observer,
            )

    assert excinfo.value.stage == "implementation"
    assert manifest.selected_issues[0]["current_state"] == "interrupted"
    interrupted_stage = cast(
        list[dict[str, object]], manifest.selected_issues[0]["stages"]
    )[0]
    assert interrupted_stage["status"] == "interrupted"
    assert interrupted_stage["failure_message"] == (
        "implementation interrupted cleanly"
    )
    finished_event = next(
        event
        for event in observer.events
        if event.event_type == "stage_finished" and event.stage_name == "implementation"
    )
    assert finished_event.status == "interrupted"
    assert finished_event.failure_message == "implementation interrupted cleanly"


def test_run_iteration_emits_stage_finished_for_terminal_skip_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "125-issue.md"
    issue_text = "# Issue 125: Generic stages\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest_dir = tmp_path / "artifacts"
    manifest_dir.mkdir()
    manifest = RunManifest(manifest_dir, cwd=tmp_path, command_line_inputs=[])
    config = make_config(issue_file)
    observer = CollectingObserver()
    backend = CapturingBackend(
        AgentResult(
            returncode=0,
            report="unused",
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )
    )
    stage = PipelineStage(
        name="implementation",
        artifact_slug="implement",
        runner=StubRunner(),
        running_state="implementation_running",
        completed_state="implementation_done",
        on_completed=lambda _context: StageOutcome.skip(
            state="review_skipped",
            transition_stage_name="review",
            stop_pipeline=True,
        ),
    )
    monkeypatch.setattr(loop_module, "pipeline_stages", lambda: (stage,))
    monkeypatch.setattr(loop_module, "current_git_branch", lambda cwd=None: "issue-125")
    monkeypatch.setattr(loop_module, "current_git_commit", lambda cwd=None: "abc123")

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            manifest_dir,
            backend,
            1,
            issue_file,
            issue_text,
            manifest=manifest,
            issue_work_context=local_issue_work_context(issue_file),
            observer=observer,
        )

    assert manifest.selected_issues[0]["current_state"] == "review_skipped"
    finished_events = [
        event
        for event in observer.events
        if event.event_type == "stage_finished" and event.stage_name == "implementation"
    ]
    assert len(finished_events) == 1
    assert finished_events[0].status == "completed"
