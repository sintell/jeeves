from __future__ import annotations

import contextlib
import os
import pty
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from jeeves_core.agent.events import (
    describe_opencode_output_line,
    process_opencode_output_line,
)
from jeeves_core.agent.streaming import stream_process_output
from jeeves_core.agent.types import AgentRequest, AgentResult
from jeeves_core.config import OpenCodeConfig, RuntimeConfig
from jeeves_core.errors import die
from jeeves_core.reports import UsageTotals
from jeeves_core.runlog import LogWriter
from jeeves_core.terminal import MUTED, LiveMessageRenderer, strip_ansi, style

OPENCODE_HOSTNAME = "192.168.50.166"
OPENCODE_WEB_URL_RE = re.compile(rf"https?://{re.escape(OPENCODE_HOSTNAME)}:\d+/?")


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


@dataclass(frozen=True)
class OpenCodeResult(AgentResult):
    pass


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
        runtime_config: RuntimeConfig,
        opencode_config: OpenCodeConfig,
        log: LogWriter,
        output_file: Path,
        server_url: str,
    ) -> None:
        self._runtime_config = runtime_config
        self._opencode_config = opencode_config
        self._log = log
        self._output_file = output_file
        self._server_url = server_url

    @staticmethod
    def _stop_process(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return

        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def run(self, request: AgentRequest) -> OpenCodeResult:
        usage = UsageTotals()
        stream_report: dict[str, str | None] = {"report": None}
        started_at = time.monotonic()
        process: subprocess.Popen[bytes] | None = None
        master_fd = -1
        slave_fd = -1
        returncode = 1

        with LiveMessageRenderer() as live_renderer:
            if self._runtime_config.debug:
                self._print_debug_header(live_renderer)

            try:
                master_fd, slave_fd = pty.openpty()
                process = subprocess.Popen(
                    self._command(request.prompt),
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
                        self._runtime_config.debug,
                        request.report_prefixes,
                    )
                    if line_report is not None:
                        stream_report["report"] = line_report

                stream_process_output(master_fd, on_line, self._output_file)
                returncode = process.wait()
            except KeyboardInterrupt:
                if process is not None:
                    self._stop_process(process)
                raise
            finally:
                if slave_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(slave_fd)
                if master_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(master_fd)
                if process is not None and process.poll() is None:
                    self._stop_process(process)

        elapsed_seconds = time.monotonic() - started_at
        return OpenCodeResult(
            returncode=returncode,
            report=stream_report["report"],
            usage=usage,
            elapsed_seconds=elapsed_seconds,
        )

    def _command(self, prompt: str) -> list[str]:
        return [
            "opencode",
            "run",
            "--attach",
            self._server_url,
            "--dir",
            str(Path.cwd()),
            "--model",
            self._opencode_config.model,
            "--format",
            "json",
            prompt,
        ]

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


class OpenCodeBackend:
    def __init__(
        self,
        runtime_config: RuntimeConfig,
        opencode_config: OpenCodeConfig,
        log: LogWriter,
        tmp_dir: Path,
    ) -> None:
        self._runtime_config = runtime_config
        self._opencode_config = opencode_config
        self._log = log
        self._tmp_dir = tmp_dir
        self._server: OpenCodeServer | None = None
        self._server_url: str | None = None

    def __enter__(self) -> OpenCodeBackend:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def run(self, request: AgentRequest) -> OpenCodeResult:
        server_url = self._ensure_server_url()
        print(style(f"OpenCode web: {server_url}", MUTED), end="\n\n")
        runner = OpenCodeRunner(
            self._runtime_config,
            self._opencode_config,
            self._log,
            request.output_file,
            server_url,
        )
        return runner.run(request)

    def close(self) -> None:
        if self._server is not None:
            self._server.stop()
            self._server = None

    def _ensure_server_url(self) -> str:
        if self._server_url is not None:
            return self._server_url

        self._server = OpenCodeServer(self._tmp_dir)
        self._server_url = self._server.start()
        self._log.line(f"OpenCode web: {self._server_url}")
        return self._server_url
