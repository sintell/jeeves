from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from jeeves_core.agent.opencode import OpenCodeBackend
from jeeves_core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.errors import die
from jeeves_core.loop import InterruptedRunError, run_loop
from jeeves_core.run_manifest import RunManifest
from jeeves_core.runlog import LogWriter
from jeeves_core.tempfiles import make_temp_dir


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def format_path(path: Path) -> str:
    resolved = path.resolve()

    try:
        return str(resolved.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(resolved)


def in_git_repository(cwd: Path) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        check=False,
        text=True,
        cwd=cwd,
    )
    return result.returncode == 0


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

    if issues_file is not None and issues_dir is not None:
        parser.error("use exactly one of --issues-file or --issues-dir")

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
        issue_source=IssueSourceConfig(
            issues_file=issues_file,
            issues_dir=issues_dir,
        ),
        runtime=RuntimeConfig(
            instruction_file=instruction_file,
            iterations=iterations,
            debug=args.debug,
            keep_temp=args.keep_temp,
        ),
        opencode=OpenCodeConfig(model=args.model),
    )


def validate_config(config: Config) -> None:
    if not in_git_repository(Path.cwd()):
        die(
            "current working directory is not inside a git repository: "
            f"{format_path(Path.cwd())}"
        )

    if config.issue_source.issues_file is not None:
        if not config.issue_source.issues_file.is_file() or not os.access(
            config.issue_source.issues_file, os.R_OK
        ):
            die(
                "issues file is not readable: "
                f"{format_path(config.issue_source.issues_file)}"
            )
    elif config.issue_source.issues_dir is not None:
        if not config.issue_source.issues_dir.is_dir() or not os.access(
            config.issue_source.issues_dir, os.R_OK | os.X_OK
        ):
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
        try:
            next(config.issue_source.issues_dir.iterdir(), None)
        except OSError:
            die(
                "issues dir is not readable: "
                f"{format_path(config.issue_source.issues_dir)}"
            )
    else:
        die("issues file or issues dir is required")

    if not config.runtime.instruction_file.is_file() or not os.access(
        config.runtime.instruction_file, os.R_OK
    ):
        die(
            "instruction file is not readable: "
            f"{format_path(config.runtime.instruction_file)}"
        )
    if shutil.which("opencode") is None:
        die("opencode is not available on PATH")


def main(argv: list[str] | None = None) -> int:
    config = parse_args(argv)
    validate_config(config)
    command_line_inputs = list(sys.argv[1:] if argv is None else argv)

    log_file = Path.cwd() / "jeeves.log"

    try:
        with make_temp_dir(config.runtime.keep_temp) as tmp_dir, LogWriter(
            log_file
        ) as log:
            manifest = RunManifest(
                tmp_dir,
                cwd=Path.cwd(),
                command_line_inputs=command_line_inputs,
            )
            completed = 0
            try:
                with OpenCodeBackend(
                    config.runtime, config.opencode, log, tmp_dir
                ) as backend:
                    completed = run_loop(config, log, tmp_dir, backend, manifest)
            except InterruptedRunError as error:
                manifest.mark_finished(
                    status="interrupted", completed_iterations=completed
                )
                log.line(error.message())
                raise
            except KeyboardInterrupt as error:
                manifest.mark_finished(
                    status="interrupted", completed_iterations=completed
                )
                log.line("interrupted")
                raise InterruptedRunError() from error
            except BaseException:
                manifest.mark_finished(status="failed", completed_iterations=completed)
                raise

            manifest.mark_finished(status="completed", completed_iterations=completed)
            log.line(f"Completed iterations: {completed}")
    except InterruptedRunError as error:
        die(error.message())
    return 0
