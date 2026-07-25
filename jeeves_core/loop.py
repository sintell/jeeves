from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, cast

from jeeves_core.agent.types import AgentBackend, AgentRequest
from jeeves_core.config import Config
from jeeves_core.errors import die
from jeeves_core.issues import (
    extract_issue_by_title,
    find_next_issue,
    issue_source_description,
)
from jeeves_core.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)
from jeeves_core.reports import (
    ImplementationReport,
    ReportParseError,
    ReportValidationError,
    ReviewReport,
    format_report,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)
from jeeves_core.run_manifest import RunManifest
from jeeves_core.runlog import LogWriter
from jeeves_core.terminal import BOLD, MUTED, style


@dataclass
class InterruptedRunError(Exception):
    issue_heading: str | None = None
    stage: str | None = None

    def message(self) -> str:
        details: list[str] = []
        if self.stage is not None:
            details.append(f"during {self.stage}")
        if self.issue_heading is not None:
            details.append(f"while handling {self.issue_heading}")
        if not details:
            return "interrupted"
        return "interrupted " + " ".join(details)


@dataclass(frozen=True)
class StageSpec:
    name: str
    prompt_builder: Callable[[Config, Path, str], str]
    expected_report_prefixes: tuple[str, ...]
    artifact_slug: str
    requires_issue_reload: bool
    report_parser: Callable[[str], object]
    report_validator: Callable[[object, str, str, str], None]
    report_logger: Callable[[LogWriter, object], None]


StageState = Literal[
    "selected",
    "implementation_running",
    "implementation_done",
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
    "implementation_done": frozenset({"review_running", "failed", "interrupted"}),
    "review_running": frozenset({"review_done", "failed", "interrupted"}),
    "review_done": frozenset(),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


@dataclass
class IterationStateMachine:
    issue_title: str
    issue_file: Path
    log: LogWriter
    manifest: RunManifest
    issue_index: int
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


def _build_implementation_stage_prompt(
    config: Config, issue_file: Path, issue_text: str
) -> str:
    return build_prompt(config.runtime.instruction_file, issue_file, issue_text)


def _build_review_stage_prompt(
    config: Config, issue_file: Path, issue_text: str
) -> str:
    del config
    return build_review_prompt(issue_file, issue_text)


def _validate_implementation_stage_report(
    report: object, issue_title: str, branch: str, commit: str
) -> None:
    implementation_report = cast(ImplementationReport, report)
    validate_implementation_report(
        implementation_report,
        issue_title=issue_title,
        branch=branch,
        commit=commit,
    )


def _validate_review_stage_report(
    report: object, issue_title: str, branch: str, commit: str
) -> None:
    del branch
    review_report = cast(ReviewReport, report)
    validate_review_report(review_report, issue_title=issue_title, commit=commit)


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


@contextmanager
def interrupt_guard(
    log: LogWriter,
    *,
    issue_heading: str,
    stage: str,
    output_file: Path,
):
    try:
        yield
    except KeyboardInterrupt as exc:
        log_stage_interrupt(
            log, issue_heading=issue_heading, stage=stage, output_file=output_file
        )
        raise InterruptedRunError(issue_heading=issue_heading, stage=stage) from exc


def build_stage_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    stage: str,
    suffix: str,
) -> Path:
    return tmp_dir / f"iteration-{iteration_number:03d}-{stage}.{suffix}"


def current_git_branch() -> str:
    result = subprocess.run(
        ["git", "branch", "--show-current"],
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def current_git_commit() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip()


def current_git_context() -> tuple[str, str]:
    return current_git_branch(), current_git_commit()


def issue_heading_title(issue_text: str) -> tuple[str, str]:
    issue_heading = issue_text.splitlines()[0]
    if ": " not in issue_heading:
        return issue_heading, issue_heading
    return issue_heading, issue_heading.split(": ", 1)[1]


def load_stage_issue_text(spec: StageSpec, issue_file: Path, issue_heading: str) -> str:
    issue_text = extract_issue_by_title(issue_file, issue_heading)
    if issue_text is None:
        die(f"completed issue section disappeared before {spec.name}: {issue_heading}")
    return issue_text


def running_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_running")


def completed_stage_state(spec: StageSpec) -> StageState:
    return cast(StageState, f"{spec.name}_done")


def log_stage_interrupt(
    log: LogWriter, *, issue_heading: str, stage: str, output_file: Path | None = None
) -> None:
    message = f"Interrupted: stage={stage} issue={issue_heading}"
    if output_file is not None:
        message += f" output={output_file}"
    log.line(message)


def record_interrupted_stage_if_started(
    manifest: RunManifest, issue_index: int, stage_name: str
) -> None:
    try:
        manifest.record_stage_finish(
            issue_index,
            stage_name=stage_name,
            status="interrupted",
            returncode=None,
            final_report_text=None,
            parsed_report=None,
            usage=None,
            elapsed_seconds=None,
        )
    except KeyError:
        return


def run_stage(
    *,
    spec: StageSpec,
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_heading: str,
    issue_title: str,
    issue_text: str,
    manifest: RunManifest,
    issue_index: int,
) -> None:
    prompt_snapshot = build_stage_artifact_path(
        tmp_dir, iteration_number, spec.artifact_slug, "prompt.md"
    )
    output_tmp = build_stage_artifact_path(
        tmp_dir, iteration_number, spec.artifact_slug, "output"
    )
    prompt = spec.prompt_builder(config, issue_file, issue_text)
    prompt_snapshot.write_text(prompt, encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name=spec.name,
        prompt_snapshot=prompt_snapshot,
        raw_output=output_tmp,
    )

    stage_label = spec.name.capitalize()
    log.line(f"=== {stage_label} {iteration_number}/{config.runtime.iterations} ===")
    log.line(f"{stage_label} prompt: {prompt_snapshot}")
    log.line(f"{stage_label} output: {output_tmp}")
    branch, commit = current_git_context()

    with interrupt_guard(
        log,
        issue_heading=issue_heading,
        stage=spec.name,
        output_file=output_tmp,
    ):
        result = backend.run(
            AgentRequest(
                prompt=prompt,
                report_prefixes=spec.expected_report_prefixes,
                output_file=output_tmp,
            )
        )
        if result.returncode != 0:
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
            )
            die(f"opencode {spec.name} failed while handling: {issue_heading}")
        if result.report is None:
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=None,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
            )
            die(
                "opencode did not return a final report starting with "
                f"'{spec.expected_report_prefixes[0]}' for: {issue_heading}"
            )

        try:
            parsed_report = spec.report_parser(result.report)
            spec.report_validator(parsed_report, issue_title, branch, commit)
        except (ReportParseError, ReportValidationError) as exc:
            manifest.record_stage_finish(
                issue_index,
                stage_name=spec.name,
                status="failed",
                returncode=result.returncode,
                final_report_text=result.report,
                parsed_report=None,
                usage=result.usage,
                elapsed_seconds=result.elapsed_seconds,
            )
            die(str(exc))

        final_report = format_report(
            result.report,
            result.usage,
            result.elapsed_seconds,
            line_formatter=lambda line: style(line, MUTED),
        )
        print(final_report, end="\n\n\n")

        log.line(f"{stage_label} token usage: {result.usage.summary()}")
        log.line(f"{stage_label} elapsed: {result.elapsed_seconds:.2f}s")
        spec.report_logger(log, parsed_report)
        manifest.record_stage_finish(
            issue_index,
            stage_name=spec.name,
            status="completed",
            returncode=result.returncode,
            final_report_text=result.report,
            parsed_report=parsed_report,
            usage=result.usage,
            elapsed_seconds=result.elapsed_seconds,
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
) -> None:
    if manifest is None:
        manifest = RunManifest(tmp_dir, cwd=Path.cwd(), command_line_inputs=[])
    issue_heading, selected_issue_title = issue_heading_title(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title=selected_issue_title,
        iteration_number=iteration_number,
        initial_state="selected",
    )
    state_machine = IterationStateMachine(
        selected_issue_title,
        issue_file,
        log,
        manifest,
        issue_index,
    )
    state_machine.transition("selected", stage_name="selection")
    print(style(issue_heading, BOLD))

    log.line(f"=== Iteration {iteration_number}/{config.runtime.iterations} ===")
    log.line(f"Issue: {issue_heading}")
    log.line(f"Issue file: {issue_file}")
    log.line(f"Temp dir: {tmp_dir}")

    stage_issue_text = issue_text
    for spec in stage_specs():
        state_machine.transition(running_stage_state(spec), stage_name=spec.name)
        try:
            if spec.requires_issue_reload:
                stage_issue_text = load_stage_issue_text(
                    spec, issue_file, issue_heading
                )
            run_stage(
                spec=spec,
                config=config,
                log=log,
                tmp_dir=tmp_dir,
                backend=backend,
                iteration_number=iteration_number,
                issue_file=issue_file,
                issue_heading=issue_heading,
                issue_title=selected_issue_title,
                issue_text=stage_issue_text,
                manifest=manifest,
                issue_index=issue_index,
            )
        except KeyboardInterrupt as exc:
            log_stage_interrupt(log, issue_heading=issue_heading, stage=spec.name)
            record_interrupted_stage_if_started(manifest, issue_index, spec.name)
            state_machine.transition("interrupted", stage_name=spec.name)
            raise InterruptedRunError(
                issue_heading=issue_heading, stage=spec.name
            ) from exc
        except InterruptedRunError:
            record_interrupted_stage_if_started(manifest, issue_index, spec.name)
            state_machine.transition("interrupted", stage_name=spec.name)
            raise
        except SystemExit:
            state_machine.transition("failed", stage_name=spec.name)
            raise
        state_machine.transition(completed_stage_state(spec), stage_name=spec.name)


def run_loop(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    manifest: RunManifest | None = None,
) -> int:
    if manifest is None:
        manifest = RunManifest(tmp_dir, cwd=Path.cwd(), command_line_inputs=[])
    completed = 0

    while completed < config.runtime.iterations:
        issue = find_next_issue(config.issue_source)
        if issue is None:
            print(
                "jeeves: no incomplete issues found in "
                f"{issue_source_description(config.issue_source)}",
                file=sys.stderr,
            )
            break

        run_iteration(
            config,
            log,
            tmp_dir,
            backend,
            completed + 1,
            issue.issue_file,
            issue.text,
            manifest,
        )
        completed += 1
        manifest.record_completed_iterations(completed)

    return completed
