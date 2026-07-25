#!/usr/bin/env python3

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from jeeves_core.agent.opencode import OpenCodeRunner, OpenCodeServer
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
from jeeves_core.terminal import (
    BOLD,
    MUTED,
    style,
)


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def run_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    server_url: str,
    backend_factory: Callable[[Path], AgentBackend],
    iteration_number: int,
    issue_file: Path,
    issue_text: str,
) -> None:
    output_tmp = tmp_dir / "opencode.output"
    review_output_tmp = tmp_dir / "opencode.review.output"
    issue_title = issue_text.splitlines()[0]
    print(style(issue_title, BOLD))

    prompt = build_prompt(config.instruction_file, issue_file, issue_text)

    log.line(f"=== Iteration {iteration_number}/{config.iterations} ===")
    log.line(f"Issue: {issue_title}")
    log.line(f"Issue file: {issue_file}")
    log.line(f"Temp dir: {tmp_dir}")
    print(style(f"OpenCode web: {server_url}", MUTED), end="\n\n")

    runner = backend_factory(output_tmp)
    result = runner.run(
        AgentRequest(
            prompt=prompt,
            report_prefixes=IMPLEMENTATION_REPORT_PREFIXES,
        )
    )

    if result.returncode != 0:
        die(f"opencode run failed while handling: {issue_title}")
    if result.report is None:
        die(
            "opencode did not return a final report starting with "
            f"'{IMPLEMENTATION_REPORT_PREFIXES[0]}' for: {issue_title}"
        )
    implemented_report = result.report

    final_report = format_report(
        implemented_report,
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
    log.line(f"=== Review {iteration_number}/{config.iterations} ===")
    print(style(f"OpenCode web: {server_url}", MUTED), end="\n\n")

    review_runner = backend_factory(review_output_tmp)
    review_result = review_runner.run(
        AgentRequest(
            prompt=review_prompt,
            report_prefixes=REVIEW_REPORT_PREFIXES,
        )
    )

    if review_result.returncode != 0:
        die(f"opencode review failed while handling: {issue_title}")
    if review_result.report is None:
        die(
            "opencode did not return a final report starting with "
            f"'{REVIEW_REPORT_PREFIXES[0]}' for: {issue_title}"
        )
    reviewed_report = review_result.report

    review_final_report = format_report(
        reviewed_report,
        review_result.usage,
        review_result.elapsed_seconds,
        line_formatter=lambda line: style(line, MUTED),
    )

    print(review_final_report, end="\n\n\n")

    log.line(f"Review token usage: {review_result.usage.summary()}")
    log.line(f"Review elapsed: {review_result.elapsed_seconds:.2f}s")


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        usage=(
            "%(prog)s [--issues-file ISSUES_FILE] [--issues-dir ISSUES_DIR] "
            "INSTRUCTION_FILE ITERATIONS\n"
            "       %(prog)s ISSUES_FILE INSTRUCTION_FILE ITERATIONS"
        ),
        description="Run opencode against incomplete issues from issue markdown files.",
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
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--keep-temp", action="store_true")
    parser.add_argument("--model", default="openai/gpt-5.4")
    args = parser.parse_args(argv)

    issues_file = args.issues_file
    issues_dir = args.issues_dir

    if issues_file is not None or issues_dir is not None:
        if len(args.paths) != 2:
            parser.error(
                "expected INSTRUCTION_FILE ITERATIONS with --issues-file or "
                "--issues-dir"
            )
        instruction_file = Path(args.paths[0])
        iterations_arg = args.paths[1]
    else:
        if len(args.paths) != 3:
            parser.error("expected ISSUES_FILE INSTRUCTION_FILE ITERATIONS")
        issues_file = Path(args.paths[0])
        instruction_file = Path(args.paths[1])
        iterations_arg = args.paths[2]

    try:
        iterations = positive_int(iterations_arg)
    except argparse.ArgumentTypeError as error:
        parser.error(f"argument ITERATIONS: {error}")

    return Config(
        issues_file=issues_file,
        issues_dir=issues_dir,
        instruction_file=instruction_file,
        iterations=iterations,
        model=args.model,
        debug=args.debug,
        keep_temp=args.keep_temp,
    )


@contextlib.contextmanager
def make_temp_dir(keep_temp: bool) -> Iterator[Path]:
    if keep_temp:
        tmp_dir = Path(tempfile.mkdtemp(prefix="jeeves."))
        yield tmp_dir
        return

    with tempfile.TemporaryDirectory(prefix="jeeves.") as tmp_dir_name:
        yield Path(tmp_dir_name)


def validate_config(config: Config) -> None:
    if config.issues_file is not None:
        if not config.issues_file.is_file() or not os.access(
            config.issues_file, os.R_OK
        ):
            die(f"issues file is not readable: {config.issues_file}")
    elif config.issues_dir is not None:
        if not config.issues_dir.is_dir() or not os.access(config.issues_dir, os.R_OK):
            die(f"issues dir is not readable: {config.issues_dir}")
    else:
        die("issues file or issues dir is required")

    if not config.instruction_file.is_file() or not os.access(
        config.instruction_file, os.R_OK
    ):
        die(f"instruction file is not readable: {config.instruction_file}")
    if shutil.which("opencode") is None:
        die("opencode is not available on PATH")


def main(argv: list[str] | None = None) -> int:
    config = parse_args(argv)
    validate_config(config)

    log_file = Path.cwd() / "jeeves.log"
    completed = 0

    with make_temp_dir(config.keep_temp) as tmp_dir, LogWriter(log_file) as log:
        server: OpenCodeServer | None = None
        try:
            while completed < config.iterations:
                issue = find_next_issue(config)
                if issue is None:
                    print(
                        "jeeves: no incomplete issues found in "
                        f"{issue_source_description(config)}",
                        file=sys.stderr,
                    )
                    break

                if server is None:
                    server = OpenCodeServer(tmp_dir)
                    server_url = server.start()
                    log.line(f"OpenCode web: {server_url}")
                else:
                    local_url = server.local_url
                    if local_url is None:
                        die("opencode web server URL is unavailable")
                    server_url = local_url

                run_iteration(
                    config,
                    log,
                    tmp_dir,
                    server_url,
                    lambda output_file: OpenCodeRunner(
                        config,
                        log,
                        output_file,
                        server_url,
                    ),
                    completed + 1,
                    issue.issue_file,
                    issue.text,
                )
                completed += 1
        finally:
            if server is not None:
                server.stop()
            log.line(f"Completed iterations: {completed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
