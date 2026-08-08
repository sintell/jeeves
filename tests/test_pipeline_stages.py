from __future__ import annotations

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
from jeeves_core.core.errors import JeevesExit
from jeeves_core.core.observer import NO_OP_HARNESS_OBSERVER, HarnessEvent
from jeeves_core.core.reports import UsageTotals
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
    pipeline_stages,
)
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
