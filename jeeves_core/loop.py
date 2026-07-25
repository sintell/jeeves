from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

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
    ReportParseError,
    ReportValidationError,
    format_report,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)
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
        log.line(
            f"Interrupted: stage={stage} issue={issue_heading} output={output_file}"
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


def run_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
    iteration_number: int,
    issue_file: Path,
    issue_text: str,
) -> None:
    output_tmp = build_stage_artifact_path(
        tmp_dir, iteration_number, "implement", "output"
    )
    prompt_snapshot = build_stage_artifact_path(
        tmp_dir, iteration_number, "implement", "prompt.md"
    )
    review_output_tmp = build_stage_artifact_path(
        tmp_dir, iteration_number, "review", "output"
    )
    review_prompt_snapshot = build_stage_artifact_path(
        tmp_dir, iteration_number, "review", "prompt.md"
    )
    issue_heading, selected_issue_title = issue_heading_title(issue_text)
    print(style(issue_heading, BOLD))

    prompt = build_prompt(config.instruction_file, issue_file, issue_text)
    prompt_snapshot.write_text(prompt, encoding="utf-8")

    log.line(f"=== Iteration {iteration_number}/{config.iterations} ===")
    log.line(f"Issue: {issue_heading}")
    log.line(f"Issue file: {issue_file}")
    log.line(f"Temp dir: {tmp_dir}")
    log.line(f"Implementation prompt: {prompt_snapshot}")
    log.line(f"Implementation output: {output_tmp}")
    implementation_branch, implementation_commit = current_git_context()

    with interrupt_guard(
        log,
        issue_heading=issue_heading,
        stage="implementation",
        output_file=output_tmp,
    ):
        result = backend.run(
            AgentRequest(
                prompt=prompt,
                report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
                output_file=output_tmp,
            )
        )
        if result.returncode != 0:
            die(f"opencode run failed while handling: {issue_heading}")
        if result.report is None:
            die(
                "opencode did not return a final report starting with "
                f"'{IMPLEMENTATION_REPORT_PREFIXES[0]}' for: {issue_heading}"
            )

        try:
            implementation_report = parse_implementation_report(result.report)
            validate_implementation_report(
                implementation_report,
                issue_title=selected_issue_title,
                branch=implementation_branch,
                commit=implementation_commit,
            )
        except (ReportParseError, ReportValidationError) as exc:
            die(str(exc))

        final_report = format_report(
            result.report,
            result.usage,
            result.elapsed_seconds,
            line_formatter=lambda line: style(line, MUTED),
        )
        print(final_report, end="\n\n\n")

        log.line(f"Token usage: {result.usage.summary()}")
        log.line(f"Elapsed: {result.elapsed_seconds:.2f}s")
        log.line(f"Implementation issue title: {implementation_report.issue_title}")
        log.line(f"Implementation branch: {implementation_report.branch}")
        log.line(f"Implementation commit: {implementation_report.commit}")
        log.line(f"Implementation quality gates: {implementation_report.quality_gates}")
        log.line(f"Implementation assumptions: {implementation_report.assumptions}")
        log.line(f"Implementation follow-up: {implementation_report.follow_up}")

    review_issue_text = extract_issue_by_title(issue_file, issue_heading)
    if review_issue_text is None:
        die(f"completed issue section disappeared before review: {issue_heading}")

    review_prompt = build_review_prompt(issue_file, review_issue_text)
    review_prompt_snapshot.write_text(review_prompt, encoding="utf-8")
    log.line(f"=== Review {iteration_number}/{config.iterations} ===")
    log.line(f"Review prompt: {review_prompt_snapshot}")
    log.line(f"Review output: {review_output_tmp}")
    _, review_commit = current_git_context()

    with interrupt_guard(
        log,
        issue_heading=issue_heading,
        stage="review",
        output_file=review_output_tmp,
    ):
        review_result = backend.run(
            AgentRequest(
                prompt=review_prompt,
                report_prefixes=REVIEW_REPORT_PREFIXES,
                output_file=review_output_tmp,
            )
        )
        if review_result.returncode != 0:
            die(f"opencode review failed while handling: {issue_heading}")
        if review_result.report is None:
            die(
                "opencode did not return a final report starting with "
                f"'{REVIEW_REPORT_PREFIXES[0]}' for: {issue_heading}"
            )

        try:
            parsed_review_report = parse_review_report(review_result.report)
            validate_review_report(
                parsed_review_report,
                issue_title=selected_issue_title,
                commit=review_commit,
            )
        except (ReportParseError, ReportValidationError) as exc:
            die(str(exc))

        review_final_report = format_report(
            review_result.report,
            review_result.usage,
            review_result.elapsed_seconds,
            line_formatter=lambda line: style(line, MUTED),
        )
        print(review_final_report, end="\n\n\n")

        log.line(f"Review token usage: {review_result.usage.summary()}")
        log.line(f"Review elapsed: {review_result.elapsed_seconds:.2f}s")
        log.line(f"Review issue title: {parsed_review_report.issue_title}")
        log.line(f"Review commit: {parsed_review_report.reviewed_commit}")
        log.line(f"Review findings: {parsed_review_report.findings}")
        log.line(f"Review notes: {parsed_review_report.review_notes}")


def run_loop(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    backend: AgentBackend,
) -> int:
    completed = 0

    while completed < config.iterations:
        issue = find_next_issue(config)
        if issue is None:
            print(
                "jeeves: no incomplete issues found in "
                f"{issue_source_description(config)}",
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
        )
        completed += 1

    return completed
