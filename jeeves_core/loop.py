from __future__ import annotations

import sys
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
from jeeves_core.reports import format_report
from jeeves_core.runlog import LogWriter
from jeeves_core.terminal import BOLD, MUTED, style


def build_stage_artifact_path(
    tmp_dir: Path,
    iteration_number: int,
    stage: str,
    suffix: str,
) -> Path:
    return tmp_dir / f"iteration-{iteration_number:03d}-{stage}.{suffix}"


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
    issue_title = issue_text.splitlines()[0]
    print(style(issue_title, BOLD))

    prompt = build_prompt(config.instruction_file, issue_file, issue_text)
    prompt_snapshot.write_text(prompt, encoding="utf-8")

    log.line(f"=== Iteration {iteration_number}/{config.iterations} ===")
    log.line(f"Issue: {issue_title}")
    log.line(f"Issue file: {issue_file}")
    log.line(f"Temp dir: {tmp_dir}")
    log.line(f"Implementation prompt: {prompt_snapshot}")
    log.line(f"Implementation output: {output_tmp}")

    result = backend.run(
        AgentRequest(
            prompt=prompt,
            report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
            output_file=output_tmp,
        )
    )

    if result.returncode != 0:
        die(f"opencode run failed while handling: {issue_title}")
    if result.report is None:
        die(
            "opencode did not return a final report starting with "
            f"'{IMPLEMENTATION_REPORT_PREFIXES[0]}' for: {issue_title}"
        )

    final_report = format_report(
        result.report,
        result.usage,
        result.elapsed_seconds,
        line_formatter=lambda line: style(line, MUTED),
    )
    print(final_report, end="\n\n\n")

    log.line(f"Token usage: {result.usage.summary()}")
    log.line(f"Elapsed: {result.elapsed_seconds:.2f}s")

    review_issue_text = extract_issue_by_title(issue_file, issue_title)
    if review_issue_text is None:
        die(f"completed issue section disappeared before review: {issue_title}")

    review_prompt = build_review_prompt(issue_file, review_issue_text)
    review_prompt_snapshot.write_text(review_prompt, encoding="utf-8")
    log.line(f"=== Review {iteration_number}/{config.iterations} ===")
    log.line(f"Review prompt: {review_prompt_snapshot}")
    log.line(f"Review output: {review_output_tmp}")

    review_result = backend.run(
        AgentRequest(
            prompt=review_prompt,
            report_prefixes=REVIEW_REPORT_PREFIXES,
            output_file=review_output_tmp,
        )
    )

    if review_result.returncode != 0:
        die(f"opencode review failed while handling: {issue_title}")
    if review_result.report is None:
        die(
            "opencode did not return a final report starting with "
            f"'{REVIEW_REPORT_PREFIXES[0]}' for: {issue_title}"
        )

    review_final_report = format_report(
        review_result.report,
        review_result.usage,
        review_result.elapsed_seconds,
        line_formatter=lambda line: style(line, MUTED),
    )
    print(review_final_report, end="\n\n\n")

    log.line(f"Review token usage: {review_result.usage.summary()}")
    log.line(f"Review elapsed: {review_result.elapsed_seconds:.2f}s")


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
