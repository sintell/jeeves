from __future__ import annotations

import contextlib
import json
import os
import pty
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from jeeves_core.core.budgets import BudgetDecision, evaluate_budgets
from jeeves_core.core.config import OpenCodeConfig, RuntimeConfig
from jeeves_core.core.errors import FailureDetails, JeevesExit, die
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.core.terminal import (
    MUTED,
    LiveMessageRenderer,
    strip_ansi,
    style,
    terminal_output_suppressed,
)
from jeeves_core.execution.acceptance_mcp import (
    LocalHttpMcpRuntime,
    RoutedAcceptanceStateService,
    build_acceptance_mcp_server,
)
from jeeves_core.execution.agent.events import (
    OpenCodeEvent,
    describe_opencode_output_line,
    event_bash_command,
    event_live_message,
    event_report,
    event_step_reason,
    event_thought_message,
    event_title,
    event_todos,
    event_tokens,
    event_tool,
    event_tool_status,
    log_opencode_event,
    parse_opencode_event,
    timeline_entries_for_event,
)
from jeeves_core.execution.agent.streaming import stream_process_output
from jeeves_core.execution.agent.types import (
    AgentRequest,
    AgentResult,
    AgentServerContext,
    LiveBudgetContext,
)
from jeeves_core.execution.planning_mcp import (
    RoutedPlanningStateService,
    build_planning_mcp_server,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter

OPENCODE_HOSTNAME = "192.168.50.166"
OPENCODE_SERVER_URL_RE = re.compile(rf"https?://{re.escape(OPENCODE_HOSTNAME)}:\d+/?")
JEEVES_ACCEPTANCE_MCP_NAME = "acceptance"


@dataclass(frozen=True)
class LiveBudgetFailure:
    details: FailureDetails


REVIEW_FORBIDDEN_COMMAND_SPLIT_RE = re.compile(r"(?:&&|\|\||;)")
REVIEW_COMMON_QUALITY_GATE_PREFIXES = (
    "pytest",
    "poetry run pytest",
    "ruff",
    "poetry run ruff",
    "mypy",
    "poetry run mypy",
    "npm test",
    "npm run test",
    "npm run build",
    "pnpm test",
    "pnpm run test",
    "pnpm run build",
    "yarn test",
    "yarn build",
    "poetry install",
    "pip install",
    "python -m pip install",
    "uv pip install",
    "npm install",
    "pnpm install",
    "yarn install",
    "bun install",
)
IMPLEMENTATION_COMMON_BUILD_TEST_COMMANDS = (
    "make test",
    "make build",
    "npm test",
    "npm run test",
    "npm run build",
    "pnpm test",
    "pnpm run test",
    "pnpm run build",
    "yarn test",
    "yarn build",
    "poetry install",
    "pip install",
    "python -m pip install",
    "uv pip install",
    "npm install",
    "pnpm install",
    "yarn install",
    "bun install",
)

IMPLEMENTATION_PYTEST_TARGET_FLAGS = {
    "-k",
    "-m",
    "--last-failed",
    "--lf",
    "--failed-first",
    "--ff",
}

IMPLEMENTATION_PYTEST_OPTIONS_WITH_VALUES = {
    "-c",
    "-n",
    "--basetemp",
    "--confcutdir",
    "--deselect",
    "--durations",
    "--ignore",
    "--ignore-glob",
    "--import-mode",
    "--cov",
    "--cov-config",
    "--cov-report",
    "--junit-prefix",
    "--last-failed-no-failures",
    "--log-file",
    "--log-file-level",
    "--log-file-mode",
    "--log-level",
    "--maxfail",
    "-o",
    "--override-ini",
    "--rootdir",
}

IMPLEMENTATION_RUFF_SUBCOMMANDS = {"check", "format"}
IMPLEMENTATION_RUFF_OPTIONS_WITH_VALUES = {"--config"}
IMPLEMENTATION_MYPY_OPTIONS_WITH_VALUES = {"--config-file"}
IMPLEMENTATION_TARGETLESS_PATHS = {".", "./", ".."}


def _normalize_command_text(command: str) -> str:
    return " ".join(command.split())


def _command_segments(command: str) -> tuple[str, ...]:
    return tuple(
        segment
        for segment in (
            _normalize_command_text(piece).lower()
            for piece in REVIEW_FORBIDDEN_COMMAND_SPLIT_RE.split(command)
        )
        if segment
    )


def _matches_command_prefix(command: str, prefix: str) -> bool:
    return command == prefix or command.startswith(f"{prefix} ")


def _command_argv(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return []


def _command_args_for_tool(command: str, tool: str) -> list[str] | None:
    argv = _command_argv(command)
    if not argv:
        return None

    poetry_prefix = ["poetry", "run", tool]
    python_module_prefix = ["python", "-m", tool]
    if argv[: len(poetry_prefix)] == poetry_prefix:
        return argv[len(poetry_prefix) :]
    if argv[: len(python_module_prefix)] == python_module_prefix:
        return argv[len(python_module_prefix) :]
    if argv[0] == tool:
        return argv[1:]
    return None


def _matches_pytest_option_with_value(arg: str) -> bool:
    return any(
        arg == option or arg.startswith(f"{option}=")
        for option in IMPLEMENTATION_PYTEST_OPTIONS_WITH_VALUES
    )


def _matches_option_with_value(arg: str, options: set[str]) -> bool:
    return any(arg == option or arg.startswith(f"{option}=") for option in options)


def _has_targeted_pytest_selector(args: list[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in IMPLEMENTATION_PYTEST_TARGET_FLAGS:
            return True
        if arg.startswith("-k") and arg != "-k":
            return True
        if arg.startswith("-m") and arg != "-m":
            return True
        if arg.startswith("-"):
            if _matches_pytest_option_with_value(arg):
                index += 2 if "=" not in arg else 1
            else:
                index += 1
            continue
        if arg not in IMPLEMENTATION_TARGETLESS_PATHS:
            return True
        index += 1
    return False


def _is_full_pytest_command(command: str) -> bool:
    args = _command_args_for_tool(command, "pytest")
    if args is None:
        return False
    return not _has_targeted_pytest_selector(args)


def _has_targeted_ruff_selector(args: list[str]) -> bool:
    if not args or args[0] not in IMPLEMENTATION_RUFF_SUBCOMMANDS:
        return False

    index = 1
    while index < len(args):
        arg = args[index]
        if arg.startswith("-"):
            if _matches_option_with_value(arg, IMPLEMENTATION_RUFF_OPTIONS_WITH_VALUES):
                index += 2 if "=" not in arg else 1
            else:
                index += 1
            continue
        if arg not in IMPLEMENTATION_TARGETLESS_PATHS:
            return True
        index += 1
    return False


def _is_full_ruff_command(command: str) -> bool:
    args = _command_args_for_tool(command, "ruff")
    if args is None:
        return False
    return not _has_targeted_ruff_selector(args)


def _has_targeted_mypy_selector(args: list[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-p", "--package", "-m", "--module"}:
            if (
                index + 1 < len(args)
                and args[index + 1] not in IMPLEMENTATION_TARGETLESS_PATHS
            ):
                return True
            index += 2
            continue
        if arg.startswith("-"):
            if _matches_option_with_value(arg, IMPLEMENTATION_MYPY_OPTIONS_WITH_VALUES):
                index += 2 if "=" not in arg else 1
            else:
                index += 1
            continue
        if arg not in IMPLEMENTATION_TARGETLESS_PATHS:
            return True
        index += 1
    return False


def _is_full_mypy_command(command: str) -> bool:
    args = _command_args_for_tool(command, "mypy")
    if args is None:
        return False
    return not _has_targeted_mypy_selector(args)


def _implementation_forbidden_bash_command(
    event: object, configured_quality_gates: tuple[str, ...]
) -> str | None:
    if not isinstance(event, OpenCodeEvent):
        return None
    command = event_bash_command(event)
    if not command:
        return None

    segments = _command_segments(command)
    if not segments:
        return None

    configured_segments = {
        _normalize_command_text(gate).lower()
        for gate in configured_quality_gates
        if gate.strip()
    }
    for segment in segments:
        if segment in configured_segments:
            return "configured quality-gate command"
        if segment in IMPLEMENTATION_COMMON_BUILD_TEST_COMMANDS:
            return "common full quality-gate command"
        if _is_full_pytest_command(segment):
            return "common full quality-gate command"
        if _is_full_ruff_command(segment):
            return "common full quality-gate command"
        if _is_full_mypy_command(segment):
            return "common full quality-gate command"
    return None


def _review_forbidden_bash_command(
    event: object, configured_quality_gates: tuple[str, ...]
) -> str | None:
    if not isinstance(event, OpenCodeEvent):
        return None
    command = event_bash_command(event)
    if not command:
        return None

    segments = _command_segments(command)
    if not segments:
        return None

    configured_segments = {
        _normalize_command_text(gate).lower()
        for gate in configured_quality_gates
        if gate.strip()
    }
    for segment in segments:
        if segment in configured_segments:
            return "configured quality-gate command"

        try:
            argv = shlex.split(segment)
        except ValueError:
            argv = []
        normalized_segment = " ".join(argv).lower() if argv else segment
        for prefix in REVIEW_COMMON_QUALITY_GATE_PREFIXES:
            if _matches_command_prefix(normalized_segment, prefix):
                return "common full quality-gate command"
    return None


def build_opencode_environment(
    *,
    model: str,
    acceptance_mcp_url: str | None = None,
    planning_mcp_url: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy() if base_env is None else base_env.copy()
    if acceptance_mcp_url is not None or planning_mcp_url is not None:
        env["OPENCODE_CONFIG_CONTENT"] = build_opencode_config_content(
            model=model,
            acceptance_mcp_url=acceptance_mcp_url,
            planning_mcp_url=planning_mcp_url,
            existing_config_content=env.get("OPENCODE_CONFIG_CONTENT"),
        )
    return env


def build_opencode_server_command() -> list[str]:
    return [
        "opencode",
        "serve",
        "--hostname",
        OPENCODE_HOSTNAME,
        "--port",
        "0",
        "--mdns",
        "--print-logs",
    ]


def build_opencode_command(
    server_url: str, model: str, prompt: str, *, cwd: Path | None = None
) -> list[str]:
    command_cwd = cwd or Path.cwd()
    return [
        "opencode",
        "run",
        "--attach",
        server_url,
        "--dir",
        str(command_cwd),
        "--model",
        model,
        "--format",
        "json",
        prompt,
    ]


def build_opencode_config_content(
    *,
    model: str,
    acceptance_mcp_url: str | None = None,
    planning_mcp_url: str | None = None,
    existing_config_content: str | None = None,
) -> str:
    config: dict[str, object] = {}
    if existing_config_content:
        with contextlib.suppress(json.JSONDecodeError):
            parsed_config = json.loads(existing_config_content)
            if isinstance(parsed_config, dict):
                config = parsed_config.copy()

    merged_mcp: dict[str, object] = {}
    existing_mcp = config.get("mcp")
    if isinstance(existing_mcp, dict):
        merged_mcp.update(existing_mcp)

    if acceptance_mcp_url is not None:
        merged_mcp[JEEVES_ACCEPTANCE_MCP_NAME] = {
            "enabled": True,
            "type": "remote",
            "url": acceptance_mcp_url,
        }
    if planning_mcp_url is not None:
        merged_mcp["planning"] = {
            "enabled": True,
            "type": "remote",
            "url": planning_mcp_url,
        }

    config["$schema"] = config.get("$schema", "https://opencode.ai/config.json")
    config["model"] = model
    config["mcp"] = merged_mcp
    return json.dumps(config)


@dataclass
class RunCollector:
    log: LogWriter
    live_renderer: LiveMessageRenderer
    debug: bool
    report_prefixes: tuple[str, ...]
    timeline_event_recorder: Callable[[str, dict[str, object]], None] | None = None
    observer: HarnessObserver = NO_OP_HARNESS_OBSERVER
    event_callback: Callable[[HarnessEvent], None] | None = None
    tool_use_guard: Callable[[OpenCodeEvent], FailureDetails | None] | None = None
    usage: UsageTotals = field(default_factory=UsageTotals)
    report: str | None = None
    live_messages: list[str] = field(default_factory=list)

    def handle_line(self, raw_line: str) -> None:
        event = parse_opencode_event(raw_line)
        if self.debug:
            summary = describe_opencode_output_line(raw_line)
            if not terminal_output_suppressed():
                print(f"debug: {summary}")
            self._emit(
                HarnessEvent(
                    event_type="backend_debug",
                    timestamp=utc_timestamp(),
                    message=summary,
                    raw_line=raw_line.rstrip("\n"),
                )
            )

        if event is None:
            json_line = raw_line.rstrip("\n")
            self.log.line(f"[raw] {json_line}")
            return

        log_opencode_event(self.log, event, self.usage)
        if self.timeline_event_recorder is not None:
            for event_type, payload in timeline_entries_for_event(event):
                self.timeline_event_recorder(event_type, payload)

        if event.event_type == "tool_use" and self.tool_use_guard is not None:
            failure = self.tool_use_guard(event)
            if failure is not None:
                return

        report = event_report(event, self.report_prefixes)
        live_message = event_live_message(event)
        thought_message = event_thought_message(event)
        if report is not None:
            self.report = report
        if live_message is not None:
            self.live_messages.append(live_message)
            self.live_renderer.update(live_message)
            self._emit(
                HarnessEvent(
                    event_type="backend_text",
                    timestamp=utc_timestamp(),
                    message=live_message,
                )
            )
        if thought_message is not None:
            self._emit(
                HarnessEvent(
                    event_type="backend_thought",
                    timestamp=utc_timestamp(),
                    message=thought_message,
                )
            )

        if event.event_type == "tool_use":
            self._emit(
                HarnessEvent(
                    event_type="backend_tool_use",
                    timestamp=utc_timestamp(),
                    tool_name=event_tool(event) or "unknown",
                    tool_title=event_title(event) or None,
                    tool_status=event_tool_status(event) or None,
                    agent_todos=event_todos(event),
                )
            )
        elif event.event_type == "step_start":
            self._emit(
                HarnessEvent(
                    event_type="backend_step_started",
                    timestamp=utc_timestamp(),
                )
            )
        elif event.event_type == "step_finish":
            step_usage = self._usage_from_tokens(event_tokens(event))
            total_usage = self._snapshot_usage()
            self._emit(
                HarnessEvent(
                    event_type="backend_step_finished",
                    timestamp=utc_timestamp(),
                    step_reason=event_step_reason(event) or "unknown",
                    stage_usage=step_usage,
                    total_usage=total_usage,
                )
            )
            if step_usage is not None:
                self._emit(
                    HarnessEvent(
                        event_type="backend_tokens_updated",
                        timestamp=utc_timestamp(),
                        stage_usage=step_usage,
                        total_usage=total_usage,
                    )
                )

    def _emit(self, event: HarnessEvent) -> None:
        if self.event_callback is not None:
            self.event_callback(event)
        emit_observer_event(self.observer, event)

    def _snapshot_usage(self) -> UsageTotals:
        return UsageTotals(
            input_tokens=self.usage.input_tokens,
            output_tokens=self.usage.output_tokens,
            reasoning_tokens=self.usage.reasoning_tokens,
            total_tokens=self.usage.total_tokens,
            cache_write_tokens=self.usage.cache_write_tokens,
            cache_read_tokens=self.usage.cache_read_tokens,
        )

    @staticmethod
    def _usage_from_tokens(tokens: dict[str, object]) -> UsageTotals | None:
        if not tokens:
            return None

        usage = UsageTotals()
        usage.add_event(tokens)
        return usage

    def result(self, returncode: int, elapsed_seconds: float) -> "OpenCodeResult":
        return OpenCodeResult(
            returncode=returncode,
            report=self.report,
            usage=self.usage,
            elapsed_seconds=elapsed_seconds,
        )


@dataclass
class PtyProcessSession:
    process: subprocess.Popen[bytes]
    master_fd: int
    slave_fd: int = -1

    @classmethod
    def start(
        cls,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
    ) -> "PtyProcessSession":
        master_fd, slave_fd = pty.openpty()
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=slave_fd,
                stderr=slave_fd,
                text=False,
                env=env,
            )
        except Exception:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)
            raise

        try:
            os.close(slave_fd)
        except Exception:
            OpenCodeRunner._stop_process(process)
            with contextlib.suppress(OSError):
                os.close(slave_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)
            raise

        return cls(process=process, master_fd=master_fd)

    def stream_output(self, on_line: Callable[[str], None], output_file: Path) -> None:
        stream_process_output(self.master_fd, on_line, output_file)

    def wait(self) -> int:
        return self.process.wait()

    def stop(self) -> None:
        OpenCodeRunner._stop_process(self.process)

    def close(self) -> None:
        if self.slave_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.slave_fd)
            self.slave_fd = -1
        if self.master_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.master_fd)
            self.master_fd = -1
        if self.process.poll() is None:
            self.stop()


@dataclass(frozen=True)
class OpenCodeResult(AgentResult):
    pass


class OpenCodeServer:
    def __init__(self, tmp_dir: Path, server_context: AgentServerContext) -> None:
        self._output_file = tmp_dir / f"opencode.{server_context}.server.output"
        self._ready = threading.Event()
        self._process: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self.local_url: str | None = None

    def start(self, *, env: dict[str, str] | None = None) -> str:
        self._process = subprocess.Popen(
            build_opencode_server_command(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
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
        die(
            f"opencode serve did not report a server URL; see {self._output_file}",
            classification="backend_start_failed",
            artifact_paths=(self._output_file,),
        )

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
                    match = OPENCODE_SERVER_URL_RE.search(strip_ansi(line))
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
        acceptance_mcp_url: str | None = None,
        planning_mcp_url: str | None = None,
    ) -> None:
        self._runtime_config = runtime_config
        self._opencode_config = opencode_config
        self._log = log
        self._output_file = output_file
        self._server_url = server_url
        self._acceptance_mcp_url = acceptance_mcp_url
        self._planning_mcp_url = planning_mcp_url
        self._cancel_requested = threading.Event()
        self._active_session: PtyProcessSession | None = None

    def cancel(self) -> None:
        self._cancel_requested.set()
        if self._active_session is not None:
            self._active_session.stop()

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
        started_at = time.monotonic()
        returncode = 1
        self._cancel_requested.clear()
        selected_model = request.model or self._opencode_config.model
        live_budget_failure: LiveBudgetFailure | None = None
        implementation_command_failure: FailureDetails | None = None
        review_command_failure: FailureDetails | None = None

        def handle_collector_event(event: HarnessEvent) -> None:
            nonlocal live_budget_failure
            live_budget = request.live_budget
            if (
                live_budget is None
                or live_budget_failure is not None
                or event.event_type != "backend_tokens_updated"
            ):
                return
            stage_usage = event.total_usage
            if stage_usage is None:
                return
            decisions = evaluate_budgets(
                live_budget.budgets,
                timing="during_stage",
                stage_name=live_budget.stage_name or "unknown",
                run_usage=live_budget.prior_run_usage + stage_usage,
                stage_usage=stage_usage,
            )
            for decision in decisions:
                self._log_budget_decision(decision)
                live_budget.record_budget_check(decision)
                self._emit_budget_checked(request, live_budget, decision)
                if decision.status != "exceeded":
                    continue
                live_budget_failure = LiveBudgetFailure(
                    details=FailureDetails(
                        classification="budget_exceeded",
                        message=decision.message,
                        issue_title=live_budget.issue_title,
                        stage=live_budget.stage_name,
                        artifact_paths=(request.output_file,),
                        backend_usage=stage_usage,
                    )
                )
                if self._active_session is not None:
                    self._active_session.stop()
                return

        def implementation_tool_use_guard(
            event: OpenCodeEvent,
        ) -> FailureDetails | None:
            nonlocal implementation_command_failure
            stage_name = request.live_budget.stage_name if request.live_budget else None
            if (
                stage_name != "implementation"
                or implementation_command_failure is not None
            ):
                return None
            reason = _implementation_forbidden_bash_command(
                event,
                self._runtime_config.quality_gates,
            )
            if reason is None:
                return None
            command = event_bash_command(event) or "<unknown>"
            implementation_command_failure = FailureDetails(
                classification="validation_failed",
                message=(
                    f"implementation invoked forbidden {reason}: {command}. "
                    "Use targeted checks only while diagnosing this failure."
                ),
                issue_title=(
                    request.live_budget.issue_title
                    if request.live_budget
                    else None
                ),
                stage=stage_name,
                artifact_paths=(request.output_file,),
            )
            if self._active_session is not None:
                self._active_session.stop()
            return implementation_command_failure

        def review_tool_use_guard(event: OpenCodeEvent) -> FailureDetails | None:
            nonlocal review_command_failure
            stage_name = request.live_budget.stage_name if request.live_budget else None
            if stage_name != "review" or review_command_failure is not None:
                return None
            reason = _review_forbidden_bash_command(
                event,
                self._runtime_config.quality_gates,
            )
            if reason is None:
                return None
            command = event_bash_command(event) or "<unknown>"
            review_command_failure = FailureDetails(
                classification="validation_failed",
                message=f"review invoked forbidden {reason}: {command}",
                issue_title=(
                    request.live_budget.issue_title
                    if request.live_budget
                    else None
                ),
                stage=stage_name,
                artifact_paths=(request.output_file,),
            )
            if self._active_session is not None:
                self._active_session.stop()
            return review_command_failure

        with LiveMessageRenderer() as live_renderer:
            collector = RunCollector(
                log=self._log,
                live_renderer=live_renderer,
                debug=self._runtime_config.debug,
                report_prefixes=request.report_prefixes,
                timeline_event_recorder=request.timeline_event_recorder,
                observer=request.observer or NO_OP_HARNESS_OBSERVER,
                event_callback=handle_collector_event,
                tool_use_guard=(
                    implementation_tool_use_guard
                    if request.live_budget is not None
                    and request.live_budget.stage_name == "implementation"
                    else review_tool_use_guard
                    if request.live_budget is not None
                    and request.live_budget.stage_name == "review"
                    else None
                ),
            )
            if self._runtime_config.debug:
                self._print_debug_header(
                    live_renderer,
                    request.observer or NO_OP_HARNESS_OBSERVER,
                )

            session: PtyProcessSession | None = None
            try:
                session = PtyProcessSession.start(
                    self._command(request.prompt, request.cwd, model=selected_model),
                    env=self._environment(model=selected_model),
                )
                self._active_session = session
                session.stream_output(collector.handle_line, self._output_file)
                returncode = session.wait()
                if implementation_command_failure is not None:
                    raise self._failure_exit(
                        details=implementation_command_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if review_command_failure is not None:
                    raise self._failure_exit(
                        details=review_command_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if live_budget_failure is not None:
                    raise self._live_budget_exit(
                        failure=live_budget_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if self._cancel_requested.is_set():
                    raise KeyboardInterrupt
            except KeyboardInterrupt:
                if session is not None:
                    session.stop()
                raise
            except Exception:
                if implementation_command_failure is not None:
                    raise self._failure_exit(
                        details=implementation_command_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if review_command_failure is not None:
                    raise self._failure_exit(
                        details=review_command_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if live_budget_failure is not None:
                    raise self._live_budget_exit(
                        failure=live_budget_failure,
                        request=request,
                        returncode=returncode,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                if self._cancel_requested.is_set():
                    if session is not None:
                        session.stop()
                    raise KeyboardInterrupt
                elapsed_seconds = time.monotonic() - started_at
                self._emit_backend_completed(
                    request.observer or NO_OP_HARNESS_OBSERVER,
                    output_path=request.output_file,
                    returncode=returncode,
                    elapsed_seconds=elapsed_seconds,
                    final_report_present=collector.report is not None,
                    total_usage=collector._snapshot_usage(),
                    status="failed",
                    suppress_errors=True,
                )
                raise
            finally:
                self._active_session = None
                if session is not None:
                    session.close()

        if self._cancel_requested.is_set():
            raise KeyboardInterrupt

        elapsed_seconds = time.monotonic() - started_at
        result = collector.result(returncode, elapsed_seconds)
        self._emit_backend_completed(
            request.observer or NO_OP_HARNESS_OBSERVER,
            output_path=request.output_file,
            returncode=returncode,
            elapsed_seconds=elapsed_seconds,
            final_report_present=result.report is not None,
            total_usage=UsageTotals(
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                reasoning_tokens=result.usage.reasoning_tokens,
                total_tokens=result.usage.total_tokens,
                cache_write_tokens=result.usage.cache_write_tokens,
                cache_read_tokens=result.usage.cache_read_tokens,
            ),
            status="completed" if returncode == 0 else "failed",
            suppress_errors=False,
        )
        return result

    def _live_budget_exit(
        self,
        *,
        failure: LiveBudgetFailure,
        request: AgentRequest,
        returncode: int,
        elapsed_seconds: float,
    ) -> JeevesExit:
        return self._failure_exit(
            details=failure.details,
            request=request,
            returncode=returncode,
            elapsed_seconds=elapsed_seconds,
        )

    def _failure_exit(
        self,
        *,
        details: FailureDetails,
        request: AgentRequest,
        returncode: int,
        elapsed_seconds: float,
    ) -> JeevesExit:
        details = FailureDetails(
            classification=details.classification,
            message=details.message,
            issue_title=details.issue_title,
            stage=details.stage,
            artifact_paths=details.artifact_paths,
            backend_usage=details.backend_usage,
            backend_returncode=returncode,
            elapsed_seconds=elapsed_seconds,
        )
        self._emit_backend_completed(
            request.observer or NO_OP_HARNESS_OBSERVER,
            output_path=request.output_file,
            returncode=returncode,
            elapsed_seconds=elapsed_seconds,
            final_report_present=False,
            total_usage=details.backend_usage or UsageTotals(),
            status="failed",
            suppress_errors=False,
        )
        return JeevesExit(details)

    def _emit_budget_checked(
        self,
        request: AgentRequest,
        live_budget: LiveBudgetContext,
        decision: BudgetDecision,
    ) -> None:
        emit_observer_event(
            request.observer or NO_OP_HARNESS_OBSERVER,
            HarnessEvent(
                event_type="budget_checked",
                timestamp=utc_timestamp(),
                run_id=live_budget.run_id,
                iteration_number=live_budget.iteration_number,
                issue_file=live_budget.issue_file,
                issue_title=live_budget.issue_title,
                stage_name=live_budget.stage_name,
                status=decision.status,
                artifact_paths=(request.output_file,),
                budget_timing=decision.timing,
                budget_scope=decision.scope,
                budget_metric=decision.metric,
                budget_observed=decision.observed,
                budget_limit=decision.limit,
            ),
        )

    def _log_budget_decision(self, decision: BudgetDecision) -> None:
        observed = (
            f"{decision.observed:.6f}"
            if isinstance(decision.observed, float)
            else str(decision.observed)
        )
        limit = (
            f"{decision.limit:.6f}"
            if isinstance(decision.limit, float)
            else str(decision.limit)
        )
        self._log.line(
            "Budget check: "
            f"timing={decision.timing} stage={decision.stage_name} "
            f"scope={decision.scope} metric={decision.metric} "
            f"status={decision.status} observed={observed} limit={limit}"
        )

    def _emit_backend_completed(
        self,
        observer: HarnessObserver,
        *,
        output_path: Path,
        returncode: int,
        elapsed_seconds: float,
        final_report_present: bool,
        total_usage: UsageTotals,
        status: str,
        suppress_errors: bool,
    ) -> None:
        if suppress_errors:
            with contextlib.suppress(Exception):
                emit_observer_event(
                    observer,
                    HarnessEvent(
                        event_type="backend_completed",
                        timestamp=utc_timestamp(),
                        status=status,
                        output_path=output_path,
                        artifact_paths=(output_path,),
                        returncode=returncode,
                        elapsed_seconds=elapsed_seconds,
                        final_report_present=final_report_present,
                        total_usage=total_usage,
                    ),
                )
            return

        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="backend_completed",
                timestamp=utc_timestamp(),
                status=status,
                output_path=output_path,
                artifact_paths=(output_path,),
                returncode=returncode,
                elapsed_seconds=elapsed_seconds,
                final_report_present=final_report_present,
                total_usage=total_usage,
            ),
        )

    def _command(self, prompt: str, cwd: Path, *, model: str) -> list[str]:
        return build_opencode_command(
            self._server_url,
            model,
            prompt,
            cwd=cwd,
        )

    def _environment(self, *, model: str) -> dict[str, str]:
        return build_opencode_environment(
            model=model,
            acceptance_mcp_url=self._acceptance_mcp_url,
            planning_mcp_url=self._planning_mcp_url,
        )

    def _print_debug_header(
        self,
        live_renderer: LiveMessageRenderer,
        observer: HarnessObserver,
    ) -> None:
        lines = [
            f"cwd={Path.cwd()}",
            f"stdout_isatty={sys.stdout.isatty()}",
            f"renderer_tty={live_renderer.is_tty}",
            f"renderer_stream={live_renderer.stream_name}",
            f"opencode_server={self._server_url}",
            f"log_file={self._log.path}",
            f"temp_dir={self._output_file.parent}",
            f"output_file={self._output_file}",
            "streaming events...",
        ]
        for line in lines:
            if not terminal_output_suppressed():
                print(f"debug: {line}")
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type="backend_debug",
                    timestamp=utc_timestamp(),
                    message=line,
                ),
            )


@dataclass(frozen=True)
class OpenCodeServerSlot:
    server: OpenCodeServer
    url: str


class OpenCodeBackend:
    def __init__(
        self,
        runtime_config: RuntimeConfig,
        opencode_config: OpenCodeConfig,
        log: LogWriter,
        tmp_dir: Path,
        observer: HarnessObserver = NO_OP_HARNESS_OBSERVER,
    ) -> None:
        self._runtime_config = runtime_config
        self._opencode_config = opencode_config
        self._log = log
        self._tmp_dir = tmp_dir
        self._observer = observer
        self.observer = observer
        self._servers: dict[AgentServerContext, OpenCodeServerSlot] = {}
        self._acceptance_mcp_url: str | None = None
        self._planning_mcp_url: str | None = None
        self._acceptance_mcp_service = RoutedAcceptanceStateService()
        self._planning_mcp_service = RoutedPlanningStateService()
        self._acceptance_mcp_runtime: LocalHttpMcpRuntime | None = None
        self._planning_mcp_runtime: LocalHttpMcpRuntime | None = None
        self._active_runner: OpenCodeRunner | None = None
        self._cancel_requested = threading.Event()

    def __enter__(self) -> OpenCodeBackend:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def run(self, request: AgentRequest) -> OpenCodeResult:
        if self._cancel_requested.is_set():
            raise KeyboardInterrupt
        server_url, server_started = self._ensure_server_url(request.server_context)
        if self._cancel_requested.is_set():
            raise KeyboardInterrupt
        if server_started and not terminal_output_suppressed():
            print(style(f"OpenCode server: {server_url}", MUTED), end="\n\n")
        if request.observer is None:
            request = replace(request, observer=self._observer)
        emit_observer_event(
            request.observer or NO_OP_HARNESS_OBSERVER,
            HarnessEvent(
                event_type="backend_started",
                timestamp=utc_timestamp(),
                status="running",
                backend_url=server_url,
                output_path=request.output_file,
                artifact_paths=(request.output_file,),
            ),
        )
        runner = OpenCodeRunner(
            self._runtime_config,
            self._opencode_config,
            self._log,
            request.output_file,
            server_url,
            **self._runner_kwargs(request.server_context),
        )
        self._active_runner = runner
        try:
            return runner.run(request)
        finally:
            self._active_runner = None

    def close(self) -> None:
        self._stop_servers()
        self._stop_mcp_runtimes()

    def cancel(self) -> None:
        self._cancel_requested.set()
        if self._active_runner is not None:
            self._active_runner.cancel()
        else:
            self._stop_servers()

    def set_acceptance_mcp_url(self, acceptance_mcp_url: str | None) -> None:
        self._acceptance_mcp_url = acceptance_mcp_url

    def set_planning_mcp_url(self, planning_mcp_url: str | None) -> None:
        self._planning_mcp_url = planning_mcp_url

    def set_acceptance_mcp_context(
        self, manifest: RunManifest, issue_index: int
    ) -> None:
        self._acceptance_mcp_service.set_context(manifest, issue_index)
        self._acceptance_mcp_url = self._ensure_acceptance_mcp_url()

    def set_planning_mcp_context(
        self, manifest: RunManifest, issue_index: int, issue_text: str
    ) -> None:
        self._planning_mcp_service.set_context(manifest, issue_index, issue_text)
        self._planning_mcp_url = self._ensure_planning_mcp_url()

    def _ensure_server_url(
        self, server_context: AgentServerContext
    ) -> tuple[str, bool]:
        slot = self._servers.get(server_context)
        if slot is not None:
            return slot.url, False

        server = OpenCodeServer(self._tmp_dir, server_context)
        url = server.start(env=self._server_environment(server_context))
        self._servers[server_context] = OpenCodeServerSlot(server=server, url=url)
        self._log.line(f"OpenCode server ({server_context}): {url}")
        return url, True

    def _server_environment(self, server_context: AgentServerContext) -> dict[str, str]:
        if server_context == "planning":
            return build_opencode_environment(
                model=self._opencode_config.model,
                planning_mcp_url=self._planning_mcp_url,
            )
        return build_opencode_environment(
            model=self._opencode_config.model,
            acceptance_mcp_url=self._acceptance_mcp_url,
        )

    def _runner_kwargs(
        self, server_context: AgentServerContext
    ) -> dict[str, str | None]:
        if server_context == "planning":
            return {"planning_mcp_url": self._planning_mcp_url}
        return {"acceptance_mcp_url": self._acceptance_mcp_url}

    def _ensure_acceptance_mcp_url(self) -> str:
        if self._acceptance_mcp_runtime is None:
            runtime = LocalHttpMcpRuntime(
                build_acceptance_mcp_server(self._acceptance_mcp_service)
            )
            runtime.start()
            if runtime.url is None:
                raise RuntimeError("acceptance MCP runtime did not report a URL")
            self._acceptance_mcp_runtime = runtime
            self._acceptance_mcp_url = runtime.url
        if self._acceptance_mcp_url is None:
            raise RuntimeError("acceptance MCP runtime did not report a URL")
        return self._acceptance_mcp_url

    def _ensure_planning_mcp_url(self) -> str:
        if self._planning_mcp_runtime is None:
            runtime = LocalHttpMcpRuntime(
                build_planning_mcp_server(self._planning_mcp_service)
            )
            runtime.start()
            if runtime.url is None:
                raise RuntimeError("planning MCP runtime did not report a URL")
            self._planning_mcp_runtime = runtime
            self._planning_mcp_url = runtime.url
        if self._planning_mcp_url is None:
            raise RuntimeError("planning MCP runtime did not report a URL")
        return self._planning_mcp_url

    def _stop_servers(self) -> None:
        slots = tuple(self._servers.values())
        self._servers.clear()
        for slot in slots:
            slot.server.stop()

    def _stop_mcp_runtimes(self) -> None:
        runtimes = (self._acceptance_mcp_runtime, self._planning_mcp_runtime)
        self._acceptance_mcp_runtime = None
        self._planning_mcp_runtime = None
        for runtime in runtimes:
            if runtime is not None:
                runtime.stop()
