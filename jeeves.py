#!/usr/bin/env python3

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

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
from jeeves_core.reports import UsageTotals, format_report
from jeeves_core.runlog import LogWriter
from jeeves_core.terminal import (
    BOLD,
    MUTED,
    LiveMessageRenderer,
    strip_ansi,
    style,
)

OPENCODE_HOSTNAME = "192.168.50.166"
OPENCODE_WEB_URL_RE = re.compile(rf"https?://{re.escape(OPENCODE_HOSTNAME)}:\d+/?")


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed




def is_thinking_text_part(part: dict[str, object]) -> bool:
    metadata = part.get("metadata")
    if isinstance(metadata, dict):
        openai_metadata = metadata.get("openai")
        if isinstance(openai_metadata, dict):
            phase = str(openai_metadata.get("phase") or "").lower()
            if phase in {"thinking", "reasoning"}:
                return True

    return str(part.get("type") or "").lower() == "thinking"


@dataclass(frozen=True)
class OpenCodeEvent:
    event_type: str
    part: dict[str, object]
    json_line: str


def parse_opencode_event(raw_line: str) -> OpenCodeEvent | None:
    json_line = raw_line.rstrip("\n")
    try:
        payload = json.loads(json_line)
    except json.JSONDecodeError:
        return None

    event_type = payload.get("type", "")
    part = payload.get("part") if isinstance(payload.get("part"), dict) else {}
    return OpenCodeEvent(str(event_type), part, json_line)


def event_report(event: OpenCodeEvent, report_prefixes: tuple[str, ...]) -> str | None:
    if event.event_type != "text":
        return None

    text = event.part.get("text") or ""
    if isinstance(text, str) and text.startswith(report_prefixes):
        return text
    return None


def event_live_message(event: OpenCodeEvent) -> str | None:
    if event.event_type != "text":
        return None

    text = event.part.get("text") or ""
    if not text or is_thinking_text_part(event.part):
        return None
    return str(text)


def log_opencode_event(
    log: LogWriter, event: OpenCodeEvent, usage: UsageTotals
) -> None:
    part = event.part
    if event.event_type == "text":
        text = part.get("text") or ""
        if not text:
            return
        log.block("text", str(text))
    elif event.event_type == "tool_use":
        tool = part.get("tool") or "unknown"
        title = part.get("title") or ""
        status = ""
        state = part.get("state")
        if isinstance(state, dict):
            status = state.get("status") or ""

        summary = str(tool)
        if title:
            summary = f"{summary}: {title}"
        if status:
            summary = f"{summary} (status: {status})"
        log.line(f"[tool_use] {summary}")
    elif event.event_type == "step_start":
        log.line("[step_start] step started")
    elif event.event_type == "step_finish":
        reason = part.get("reason") or "unknown"
        log.line(f"[step_finish] reason: {reason}")
        tokens = part.get("tokens")
        if isinstance(tokens, dict):
            usage.add_event(tokens)
    else:
        log.line(f"[{event.event_type}] {event.json_line}")


def process_opencode_output_line(
    raw_line: str,
    log: LogWriter,
    usage: UsageTotals,
    report_prefixes: tuple[str, ...],
) -> tuple[str | None, str | None]:
    event = parse_opencode_event(raw_line)
    if event is None:
        json_line = raw_line.rstrip("\n")
        log.line(f"[raw] {json_line}")
        return None, None

    log_opencode_event(log, event, usage)
    return event_report(event, report_prefixes), event_live_message(event)


def describe_opencode_output_line(raw_line: str) -> str:
    event = parse_opencode_event(raw_line)
    if event is None:
        json_line = raw_line.rstrip("\n")
        return f"raw len={len(json_line)}"

    part = event.part
    part_type = str(part.get("type") or "")
    text = str(part.get("text") or "")
    title = str(part.get("title") or "")
    tool = str(part.get("tool") or "")
    phase = ""

    metadata = part.get("metadata")
    if isinstance(metadata, dict):
        openai_metadata = metadata.get("openai")
        if isinstance(openai_metadata, dict):
            phase = str(openai_metadata.get("phase") or "")

    parts = [f"event={event.event_type}"]
    if part_type:
        parts.append(f"part={part_type}")
    if phase:
        parts.append(f"phase={phase}")
    if tool:
        parts.append(f"tool={tool}")
    if title:
        parts.append(f"title={title!r}")
    if text:
        parts.append(f"text_len={len(text)}")
        parts.append(f"text_preview={text.splitlines()[0][:80]!r}")

    return " ".join(parts)


def handle_stream_line(
    raw_line: str,
    log: LogWriter,
    usage: UsageTotals,
    live_renderer: LiveMessageRenderer,
    debug: bool,
    report_prefixes: tuple[str, ...],
) -> str | None:
    if debug:
        print(f"debug: {describe_opencode_output_line(raw_line)}")

    report, live_message = process_opencode_output_line(
        raw_line,
        log,
        usage,
        report_prefixes,
    )
    if live_message is not None:
        live_renderer.update(live_message)
    return report


def stream_process_output(
    master_fd: int,
    on_line: Callable[[str], None],
    output_file: Path,
) -> None:
    decoder = "utf-8"
    pending = ""

    with output_file.open("w", encoding="utf-8") as stream_log:
        while True:
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break

            if not chunk:
                break

            text = chunk.decode(decoder, errors="replace")
            pending += text

            while True:
                newline_index = pending.find("\n")
                if newline_index < 0:
                    break

                line = pending[: newline_index + 1]
                stream_log.write(line)
                stream_log.flush()
                on_line(line)
                pending = pending[newline_index + 1 :]

        if pending:
            stream_log.write(pending)
            stream_log.flush()
            on_line(pending)


@dataclass(frozen=True)
class OpenCodeResult:
    returncode: int
    report: str | None
    usage: UsageTotals
    elapsed_seconds: float


class OpenCodeServer:
    def __init__(self, tmp_dir: Path) -> None:
        self._output_file = tmp_dir / "opencode.server.output"
        self._ready = threading.Event()
        self._process: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self.local_url: str | None = None

    def start(self) -> str:
        self._process = subprocess.Popen(
            [
                "opencode",
                "web",
                "--hostname",
                OPENCODE_HOSTNAME,
                "--port",
                "0",
                "--mdns",
                "--print-logs",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._reader_thread = threading.Thread(target=self._read_output, daemon=True)
        self._reader_thread.start()

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._ready.wait(0.1) and self.local_url is not None:
                return self.local_url
            if self._process.poll() is not None:
                break

        self.stop()
        die(f"opencode web did not report a web URL; see {self._output_file}")

    def stop(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()

        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2)

    def _read_output(self) -> None:
        assert self._process is not None
        assert self._process.stdout is not None

        with self._output_file.open("w", encoding="utf-8") as output:
            for line in self._process.stdout:
                output.write(line)
                output.flush()

                if self.local_url is None:
                    match = OPENCODE_WEB_URL_RE.search(strip_ansi(line))
                    if match is not None:
                        self.local_url = match.group(0).rstrip("/")
                        self._ready.set()

        self._ready.set()


class OpenCodeRunner:
    def __init__(
        self,
        config: Config,
        log: LogWriter,
        output_file: Path,
        server_url: str,
    ) -> None:
        self._config = config
        self._log = log
        self._output_file = output_file
        self._server_url = server_url

    def run(
        self,
        prompt: str,
        report_prefixes: tuple[str, ...] = IMPLEMENTATION_REPORT_PREFIXES,
    ) -> OpenCodeResult:
        usage = UsageTotals()
        stream_report: dict[str, str | None] = {"report": None}
        started_at = time.monotonic()
        process: subprocess.Popen[bytes] | None = None
        master_fd = -1
        slave_fd = -1
        returncode = 1

        with LiveMessageRenderer() as live_renderer:
            if self._config.debug:
                self._print_debug_header(live_renderer)

            try:
                master_fd, slave_fd = pty.openpty()
                process = subprocess.Popen(
                    [
                        "opencode",
                        "run",
                        "--attach",
                        self._server_url,
                        "--dir",
                        str(Path.cwd()),
                        "--model",
                        self._config.model,
                        "--format",
                        "json",
                        prompt,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    text=False,
                )
                os.close(slave_fd)
                slave_fd = -1

                def on_line(raw_line: str) -> None:
                    line_report = handle_stream_line(
                        raw_line,
                        self._log,
                        usage,
                        live_renderer,
                        self._config.debug,
                        report_prefixes,
                    )
                    if line_report is not None:
                        stream_report["report"] = line_report

                stream_process_output(master_fd, on_line, self._output_file)
                returncode = process.wait()
            finally:
                if slave_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(slave_fd)
                if master_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(master_fd)
                if process is not None and process.poll() is None:
                    process.wait()

        elapsed_seconds = time.monotonic() - started_at
        return OpenCodeResult(
            returncode=returncode,
            report=stream_report["report"],
            usage=usage,
            elapsed_seconds=elapsed_seconds,
        )

    def _print_debug_header(self, live_renderer: LiveMessageRenderer) -> None:
        print(f"debug: cwd={Path.cwd()}")
        print(f"debug: stdout_isatty={sys.stdout.isatty()}")
        print(f"debug: renderer_tty={live_renderer.is_tty}")
        print(f"debug: renderer_stream={live_renderer.stream_name}")
        print(f"debug: opencode_server={self._server_url}")
        print(f"debug: log_file={self._log.path}")
        print(f"debug: temp_dir={self._output_file.parent}")
        print(f"debug: output_file={self._output_file}")
        print("debug: streaming events...")


def run_iteration(
    config: Config,
    log: LogWriter,
    tmp_dir: Path,
    server_url: str,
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

    runner = OpenCodeRunner(config, log, output_tmp, server_url)
    result = runner.run(prompt)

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

    review_runner = OpenCodeRunner(config, log, review_output_tmp, server_url)
    review_result = review_runner.run(review_prompt, REVIEW_REPORT_PREFIXES)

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
