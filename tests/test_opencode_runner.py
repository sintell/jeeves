from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import jeeves_core.execution.agent.opencode as opencode_module
from jeeves_core.core.budgets import BudgetDecision
from jeeves_core.core.config import BudgetConfig, OpenCodeConfig, RuntimeConfig
from jeeves_core.core.errors import JeevesExit
from jeeves_core.core.observer import AgentTodoItem, HarnessEvent
from jeeves_core.core.reports import UsageTotals
from jeeves_core.core.terminal import suppress_terminal_output
from jeeves_core.execution.agent.opencode import (
    OpenCodeBackend,
    OpenCodeRunner,
    PtyProcessSession,
    RunCollector,
    _implementation_forbidden_bash_command,
    _review_forbidden_bash_command,
    build_opencode_command,
    build_opencode_config_content,
    build_opencode_environment,
    build_opencode_server_command,
)
from jeeves_core.execution.agent.types import (
    AgentRequest,
    AgentResult,
    LiveBudgetContext,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


class FakeLiveRenderer:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def update(self, message: str) -> None:
        self.messages.append(message)


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.events: list[str] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.events.append("terminate")
        self.returncode = 130

    def kill(self) -> None:
        self.events.append("kill")
        self.returncode = -9


class CollectingObserver:
    def __init__(self) -> None:
        self.events: list[HarnessEvent] = []

    def on_event(self, event: HarnessEvent) -> None:
        self.events.append(event)


class FakeStreamingSession:
    def __init__(self, lines: tuple[str, ...]) -> None:
        self.lines = lines
        self.returncode = 0
        self.stop_calls = 0
        self.closed = False

    def stream_output(self, on_line: object, output_file: Path) -> None:
        assert callable(on_line)
        with output_file.open("w", encoding="utf-8") as stream:
            for line in self.lines:
                stream.write(line)
                stream.flush()
                on_line(line)
                if self.stop_calls:
                    break

    def wait(self) -> int:
        return self.returncode

    def stop(self) -> None:
        self.stop_calls += 1
        self.returncode = 130

    def close(self) -> None:
        self.closed = True


def test_build_opencode_command_isolated_from_runner_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.Path.cwd",
        lambda: Path("/worktree"),
    )

    assert build_opencode_command("http://127.0.0.1:4321", "test-model", "prompt") == [
        "opencode",
        "run",
        "--attach",
        "http://127.0.0.1:4321",
        "--dir",
        "/worktree",
        "--model",
        "test-model",
        "--format",
        "json",
        "prompt",
    ]


def test_build_opencode_server_command_uses_headless_serve() -> None:
    assert build_opencode_server_command()[:2] == ["opencode", "serve"]


def test_build_opencode_config_content_injects_selected_model_and_remote_mcp() -> None:
    payload = json.loads(
        build_opencode_config_content(
            model="openai/gpt-5.4",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        )
    )

    assert payload == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "mcp": {
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            }
        },
    }


def test_build_opencode_config_content_injects_planning_mcp() -> None:
    payload = json.loads(
        build_opencode_config_content(
            model="openai/gpt-5.4",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
            planning_mcp_url="http://127.0.0.1:8766/mcp",
        )
    )

    assert payload["mcp"] == {
        "acceptance": {
            "enabled": True,
            "type": "remote",
            "url": "http://127.0.0.1:8765/mcp",
        },
        "planning": {
            "enabled": True,
            "type": "remote",
            "url": "http://127.0.0.1:8766/mcp",
        },
    }


def test_build_opencode_environment_sets_inline_mcp_config() -> None:
    env = build_opencode_environment(
        model="openai/gpt-5.4",
        acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        base_env={"KEEP": "1"},
    )

    assert env["KEEP"] == "1"
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"] == {
        "acceptance": {
            "enabled": True,
            "type": "remote",
            "url": "http://127.0.0.1:8765/mcp",
        }
    }


def test_backend_keeps_separate_server_slots_alive_until_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    started_mcp_configs: list[tuple[str, dict[str, object]]] = []
    runner_calls: list[tuple[Path, str, str | None, str | None]] = []
    stopped: list[str] = []

    class FakeServer:
        def __init__(self, _tmp_dir: Path, server_context: str) -> None:
            self.server_context = server_context

        def start(self, *, env: dict[str, str] | None = None) -> str:
            assert env is not None
            payload = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            started_mcp_configs.append((self.server_context, payload["mcp"]))
            return f"http://127.0.0.1:432{len(started_mcp_configs)}"

        def stop(self) -> None:
            stopped.append(self.server_context)

    class FakeRunner:
        def __init__(
            self,
            _runtime_config: RuntimeConfig,
            _opencode_config: OpenCodeConfig,
            _log: LogWriter,
            output_file: Path,
            server_url: str,
            acceptance_mcp_url: str | None = None,
            planning_mcp_url: str | None = None,
        ) -> None:
            runner_calls.append(
                (output_file, server_url, acceptance_mcp_url, planning_mcp_url)
            )

        def run(self, request: AgentRequest) -> AgentResult:
            return AgentResult(
                returncode=0,
                report=request.report_prefixes[0],
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    monkeypatch.setattr(opencode_module, "OpenCodeServer", FakeServer)
    monkeypatch.setattr(opencode_module, "OpenCodeRunner", FakeRunner)

    with LogWriter(tmp_path / "jeeves.log") as log:
        with OpenCodeBackend(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path,
        ) as backend:
            backend.set_acceptance_mcp_url("http://127.0.0.1:8765/mcp")
            backend.run(
                AgentRequest(
                    prompt="implementation",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "implementation.output",
                    model="openai/o3",
                )
            )
            backend.set_acceptance_mcp_url("http://127.0.0.1:8767/mcp")
            backend.run(
                AgentRequest(
                    prompt="review",
                    report_prefixes=("Reviewed issue",),
                    output_file=tmp_path / "review.output",
                )
            )
            backend.set_planning_mcp_url("http://127.0.0.1:8766/mcp")
            backend.run(
                AgentRequest(
                    prompt="planning",
                    report_prefixes=("Planned issue",),
                    output_file=tmp_path / "planning.output",
                    server_context="planning",
                    model="openai/gpt-5.5",
                )
            )
            backend.set_planning_mcp_url("http://127.0.0.1:8768/mcp")
            backend.run(
                AgentRequest(
                    prompt="planning again",
                    report_prefixes=("Planned issue",),
                    output_file=tmp_path / "planning-again.output",
                    server_context="planning",
                )
            )
            assert stopped == []

    assert started_mcp_configs == [
        (
            "default",
            {
                "acceptance": {
                    "enabled": True,
                    "type": "remote",
                    "url": "http://127.0.0.1:8765/mcp",
                }
            },
        ),
        (
            "planning",
            {
                "planning": {
                    "enabled": True,
                    "type": "remote",
                    "url": "http://127.0.0.1:8766/mcp",
                }
            },
        ),
    ]
    assert runner_calls == [
        (
            tmp_path / "implementation.output",
            "http://127.0.0.1:4321",
            "http://127.0.0.1:8765/mcp",
            None,
        ),
        (
            tmp_path / "review.output",
            "http://127.0.0.1:4321",
            "http://127.0.0.1:8767/mcp",
            None,
        ),
        (
            tmp_path / "planning.output",
            "http://127.0.0.1:4322",
            None,
            "http://127.0.0.1:8766/mcp",
        ),
        (
            tmp_path / "planning-again.output",
            "http://127.0.0.1:4322",
            None,
            "http://127.0.0.1:8768/mcp",
        ),
    ]
    assert stopped == ["default", "planning"]


def test_backend_session_mcp_contexts_keep_urls_stable_across_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp_urls: list[str] = []
    mcp_started: list[str] = []
    mcp_stopped: list[str] = []
    runner_calls: list[tuple[str, str | None, str | None]] = []

    class FakeMcpRuntime:
        def __init__(self, _server: object) -> None:
            self.url = f"http://127.0.0.1:876{len(mcp_urls) + 1}/mcp"
            mcp_urls.append(self.url)

        def start(self) -> None:
            mcp_started.append(self.url)

        def stop(self) -> None:
            mcp_stopped.append(self.url)

    class FakeServer:
        def __init__(self, _tmp_dir: Path, server_context: str) -> None:
            self.server_context = server_context

        def start(self, *, env: dict[str, str] | None = None) -> str:
            assert env is not None
            return f"http://127.0.0.1:432/{self.server_context}"

        def stop(self) -> None:
            return None

    class FakeRunner:
        def __init__(
            self,
            _runtime_config: RuntimeConfig,
            _opencode_config: OpenCodeConfig,
            _log: LogWriter,
            _output_file: Path,
            server_url: str,
            acceptance_mcp_url: str | None = None,
            planning_mcp_url: str | None = None,
        ) -> None:
            runner_calls.append((server_url, acceptance_mcp_url, planning_mcp_url))

        def run(self, request: AgentRequest) -> AgentResult:
            return AgentResult(
                returncode=0,
                report=request.report_prefixes[0],
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    monkeypatch.setattr(opencode_module, "LocalHttpMcpRuntime", FakeMcpRuntime)
    monkeypatch.setattr(opencode_module, "OpenCodeServer", FakeServer)
    monkeypatch.setattr(opencode_module, "OpenCodeRunner", FakeRunner)
    manifest = RunManifest(tmp_path, cwd=tmp_path, command_line_inputs=[])
    manifest.selected_issues.extend([{"issue_title": "one"}, {"issue_title": "two"}])

    with LogWriter(tmp_path / "jeeves.log") as log:
        with OpenCodeBackend(
            RuntimeConfig(iterations=2, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path,
        ) as backend:
            backend.set_acceptance_mcp_context(manifest, 0)
            backend.run(
                AgentRequest(
                    prompt="implementation one",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "one.output",
                )
            )
            backend.set_acceptance_mcp_context(manifest, 1)
            backend.run(
                AgentRequest(
                    prompt="implementation two",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "two.output",
                )
            )
            backend.set_planning_mcp_context(manifest, 1, "# Issue 2: two")
            backend.run(
                AgentRequest(
                    prompt="planning two",
                    report_prefixes=("Planned issue",),
                    output_file=tmp_path / "planning-two.output",
                    server_context="planning",
                )
            )
            backend.set_planning_mcp_context(manifest, 0, "# Issue 1: one")
            backend.run(
                AgentRequest(
                    prompt="planning one",
                    report_prefixes=("Planned issue",),
                    output_file=tmp_path / "planning-one.output",
                    server_context="planning",
                )
            )

    assert mcp_started == [
        "http://127.0.0.1:8761/mcp",
        "http://127.0.0.1:8762/mcp",
    ]
    assert runner_calls == [
        (
            "http://127.0.0.1:432/default",
            "http://127.0.0.1:8761/mcp",
            None,
        ),
        (
            "http://127.0.0.1:432/default",
            "http://127.0.0.1:8761/mcp",
            None,
        ),
        (
            "http://127.0.0.1:432/planning",
            None,
            "http://127.0.0.1:8762/mcp",
        ),
        (
            "http://127.0.0.1:432/planning",
            None,
            "http://127.0.0.1:8762/mcp",
        ),
    ]
    assert mcp_stopped == mcp_started


def test_build_opencode_config_content_merges_existing_inline_mcp_servers() -> None:
    payload = json.loads(
        build_opencode_config_content(
            model="openai/gpt-5.4",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
            existing_config_content=json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "share": "disabled",
                    "mcp": {
                        "repo-server": {
                            "type": "remote",
                            "url": "https://repo.example.test/mcp",
                        }
                    },
                }
            ),
        )
    )

    assert payload == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "share": "disabled",
        "mcp": {
            "repo-server": {
                "type": "remote",
                "url": "https://repo.example.test/mcp",
            },
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            },
        },
    }


def test_build_opencode_config_content_ignores_malformed_inline_config() -> None:
    payload = json.loads(
        build_opencode_config_content(
            model="openai/gpt-5.4",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
            existing_config_content="{not-json",
        )
    )

    assert payload == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "mcp": {
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            }
        },
    }


def test_run_collector_tracks_report_live_messages_usage_and_logs(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "jeeves.log"
    renderer = FakeLiveRenderer()
    report_text = "\n".join(
        [
            "Implemented issue: Clean up runner process lifecycle",
            "Branch: test",
            "Changed files: abc123",
            "Quality gates: pytest",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )
    text_event = json.dumps(
        {"type": "text", "part": {"type": "text", "text": report_text}}
    )
    thought_event = json.dumps(
        {
            "type": "text",
            "part": {"type": "thinking", "text": "quiet reasoning"},
        }
    )
    step_finish_event = json.dumps(
        {
            "type": "step_finish",
            "part": {
                "reason": "done",
                "tokens": {
                    "input": 11,
                    "output": 7,
                    "reasoning": 5,
                    "total": 23,
                    "cache": {"write": 3, "read": 2},
                },
            },
        }
    )
    tool_use_event = json.dumps(
        {
            "type": "tool_use",
            "part": {
                "type": "tool_use",
                "tool": "bash",
                "title": "Run tests",
                "state": {"status": "completed"},
            },
        }
    )
    callback_events: list[HarnessEvent] = []

    with LogWriter(log_path) as log:
        collector = RunCollector(
            log=log,
            live_renderer=renderer,  # type: ignore[arg-type]
            debug=False,
            report_prefixes=("Implemented issue",),
            event_callback=callback_events.append,
        )
        collector.handle_line(f"{thought_event}\n")
        collector.handle_line(f"{text_event}\n")
        collector.handle_line(f"{tool_use_event}\n")
        collector.handle_line(f"{step_finish_event}\n")

    assert collector.report == (
        "Implemented issue: Clean up runner process lifecycle\n"
        "Branch: test\n"
        "Changed files: abc123\n"
        "Quality gates: pytest\n"
        "Assumptions: none\n"
        "Follow-up: none"
    )
    assert collector.live_messages == [report_text]
    assert renderer.messages == collector.live_messages
    assert collector.usage.input_tokens == 11
    assert collector.usage.output_tokens == 7
    assert collector.usage.reasoning_tokens == 5
    assert collector.usage.total_tokens == 23
    assert collector.usage.cache_write_tokens == 3
    assert collector.usage.cache_read_tokens == 2
    assert [event.event_type for event in callback_events] == [
        "backend_thought",
        "backend_text",
        "backend_tool_use",
        "backend_step_finished",
        "backend_tokens_updated",
    ]
    assert callback_events[0].message == "quiet reasoning"
    assert callback_events[2].tool_name == "bash"
    assert callback_events[2].tool_title == "Run tests"
    assert callback_events[2].tool_status == "completed"
    assert callback_events[3].step_reason == "done"
    assert callback_events[3].stage_usage is not None
    assert callback_events[3].stage_usage.total_tokens == 23
    assert callback_events[3].total_usage is not None
    assert callback_events[3].total_usage.total_tokens == 23
    assert callback_events[4].stage_usage is not None
    assert callback_events[4].stage_usage.input_tokens == 11
    assert callback_events[4].stage_usage.output_tokens == 7
    assert callback_events[4].stage_usage.reasoning_tokens == 5
    assert callback_events[4].stage_usage.cache_write_tokens == 3
    assert callback_events[4].stage_usage.cache_read_tokens == 2
    assert log_path.read_text(encoding="utf-8") == (
        "[text]\n"
        "quiet reasoning\n"
        "[text]\n"
        "Implemented issue: Clean up runner process lifecycle\n"
        "Branch: test\n"
        "Changed files: abc123\n"
        "Quality gates: pytest\n"
        "Assumptions: none\n"
        "Follow-up: none\n"
        "[tool_use] bash: Run tests (status: completed)\n"
        "[step_finish] reason: done\n"
    )


def test_run_collector_preserves_todowrite_snapshot_on_backend_tool_event(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "jeeves.log"
    callback_events: list[HarnessEvent] = []
    todowrite_event = json.dumps(
        {
            "type": "tool_use",
            "part": {
                "type": "tool_use",
                "tool": "todowrite",
                "state": {"status": "completed"},
                "input": {
                    "todos": [
                        {
                            "content": "Implement snapshot",
                            "status": "in_progress",
                            "priority": "high",
                        },
                        {
                            "content": "Run tests",
                            "status": "pending",
                            "priority": "medium",
                        },
                    ]
                },
            },
        }
    )

    with LogWriter(log_path) as log:
        collector = RunCollector(
            log=log,
            live_renderer=FakeLiveRenderer(),  # type: ignore[arg-type]
            debug=False,
            report_prefixes=("Implemented issue",),
            event_callback=callback_events.append,
        )
        collector.handle_line(f"{todowrite_event}\n")

    assert [event.event_type for event in callback_events] == ["backend_tool_use"]
    assert callback_events[0].tool_name == "todowrite"
    assert callback_events[0].agent_todos == (
        AgentTodoItem(
            content="Implement snapshot",
            status="in_progress",
            priority="high",
        ),
        AgentTodoItem(content="Run tests", status="pending", priority="medium"),
    )


def test_run_collector_emits_debug_diagnostics_only_when_enabled(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "jeeves.log"
    observer = CollectingObserver()

    with LogWriter(log_path) as log:
        collector = RunCollector(
            log=log,
            live_renderer=FakeLiveRenderer(),  # type: ignore[arg-type]
            debug=True,
            report_prefixes=("Implemented issue",),
            observer=observer,
        )
        collector.handle_line(
            '{"type":"text","part":{"type":"thinking","text":"hide"}}\n'
        )
        collector.handle_line("not json\n")

    debug_events = [
        event for event in observer.events if event.event_type == "backend_debug"
    ]
    assert len(debug_events) == 2
    assert (
        debug_events[0].message
        == "event=text part=thinking text_len=4 text_preview='hide'"
    )
    assert debug_events[1].message == "raw len=8"
    assert debug_events[1].raw_line == "not json"


def test_pty_process_session_closes_descriptors_and_stops_active_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = os.pipe()
    original_close = os.close
    closed_fds: list[int] = []
    fake_process = FakeProcess()

    def close_and_record(fd: int) -> None:
        closed_fds.append(fd)
        original_close(fd)

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.pty.openpty",
        lambda: (master_fd, slave_fd),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.subprocess.Popen",
        lambda *args, **kwargs: fake_process,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.os.close", close_and_record
    )

    session = PtyProcessSession.start(["opencode", "run"])
    session.close()

    assert session.master_fd == -1
    assert session.slave_fd == -1
    assert closed_fds == [slave_fd, master_fd]
    assert fake_process.events == ["terminate"]


def test_pty_process_session_start_cleans_up_when_closing_slave_fd_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    master_fd, slave_fd = os.pipe()
    original_close = os.close
    closed_fds: list[int] = []
    fake_process = FakeProcess()
    failing_close_seen = False

    def close_with_failure(fd: int) -> None:
        nonlocal failing_close_seen

        closed_fds.append(fd)
        if fd == slave_fd and not failing_close_seen:
            failing_close_seen = True
            raise OSError("close failed")
        original_close(fd)

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.pty.openpty",
        lambda: (master_fd, slave_fd),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.subprocess.Popen",
        lambda *args, **kwargs: fake_process,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.os.close", close_with_failure
    )

    with pytest.raises(OSError, match="close failed"):
        PtyProcessSession.start(["opencode", "run"])

    assert fake_process.events == ["terminate"]
    assert closed_fds == [slave_fd, slave_fd, master_fd]


def test_runner_closes_session_on_stream_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_events: list[str] = []
    observer = CollectingObserver()

    class FakeSession:
        def stream_output(self, _on_line: object, _output_file: Path) -> None:
            raise RuntimeError("boom")

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            close_events.append("stop")

        def close(self) -> None:
            close_events.append("close")

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: FakeSession(),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(RuntimeError, match="boom"):
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                )
            )

    assert close_events == ["close"]
    assert observer.events[-1].event_type == "backend_completed"
    assert observer.events[-1].status == "failed"
    assert observer.events[-1].returncode == 1
    assert observer.events[-1].final_report_present is False


def test_runner_sets_opencode_config_content_for_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            return None

    def fake_start(
        command: list[str], *, env: dict[str, str] | None = None
    ) -> FakeSession:
        seen["command"] = command
        seen["env"] = env
        return FakeSession()

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        fake_start,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
            )
        )

    assert result.returncode == 0
    assert seen["command"] == [
        "opencode",
        "run",
        "--attach",
        "http://127.0.0.1:4321",
        "--dir",
        str(Path.cwd()),
        "--model",
        "openai/gpt-5.4",
        "--format",
        "json",
        "prompt",
    ]
    env = seen["env"]
    assert isinstance(env, dict)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "mcp": {
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            }
        },
    }


def test_runner_uses_request_model_override_for_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            return None

    def fake_start(
        command: list[str], *, env: dict[str, str] | None = None
    ) -> FakeSession:
        seen["command"] = command
        seen["env"] = env
        return FakeSession()

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        fake_start,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
                model="openai/o3",
            )
        )

    assert result.returncode == 0
    assert seen["command"] == [
        "opencode",
        "run",
        "--attach",
        "http://127.0.0.1:4321",
        "--dir",
        str(Path.cwd()),
        "--model",
        "openai/o3",
        "--format",
        "json",
        "prompt",
    ]
    env = seen["env"]
    assert isinstance(env, dict)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["model"] == "openai/o3"


def test_runner_merges_inherited_opencode_config_content_for_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            return None

    def fake_start(
        command: list[str], *, env: dict[str, str] | None = None
    ) -> FakeSession:
        seen["command"] = command
        seen["env"] = env
        return FakeSession()

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        fake_start,
    )
    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT",
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "share": "disabled",
                "mcp": {
                    "repo-server": {
                        "type": "remote",
                        "url": "https://repo.example.test/mcp",
                    }
                },
            }
        ),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
            )
        )

    assert result.returncode == 0
    env = seen["env"]
    assert isinstance(env, dict)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "share": "disabled",
        "mcp": {
            "repo-server": {
                "type": "remote",
                "url": "https://repo.example.test/mcp",
            },
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            },
        },
    }


def test_runner_ignores_malformed_inherited_opencode_config_content_for_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            return None

    def fake_start(
        command: list[str], *, env: dict[str, str] | None = None
    ) -> FakeSession:
        seen["command"] = command
        seen["env"] = env
        return FakeSession()

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        fake_start,
    )
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "{not-json")

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
            acceptance_mcp_url="http://127.0.0.1:8765/mcp",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
            )
        )

    assert result.returncode == 0
    env = seen["env"]
    assert isinstance(env, dict)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
        "$schema": "https://opencode.ai/config.json",
        "model": "openai/gpt-5.4",
        "mcp": {
            "acceptance": {
                "enabled": True,
                "type": "remote",
                "url": "http://127.0.0.1:8765/mcp",
            }
        },
    }


def test_runner_emits_backend_completion_event_when_observer_dispatch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            pass

    class RaisingObserver:
        def __init__(self) -> None:
            self.events: list[HarnessEvent] = []

        def on_event(self, event: HarnessEvent) -> None:
            self.events.append(event)
            if event.event_type == "backend_text":
                raise RuntimeError("observer boom")
            if event.event_type == "backend_completed":
                raise RuntimeError("completion boom")

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: FakeSession(),
    )

    observer = RaisingObserver()

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(
            RuntimeError,
            match="observer callback failed for event backend_text",
        ):
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                )
            )

    assert [event.event_type for event in observer.events] == [
        "backend_text",
        "backend_completed",
    ]
    assert observer.events[-1].status == "failed"
    assert observer.events[-1].returncode == 1
    assert observer.events[-1].final_report_present is True


def test_runner_emits_backend_completion_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done\\nBranch: test\\n'
                "Changed files: abc123\\nQuality gates: pytest\\n"
                'Assumptions: none\\nFollow-up: none"}}\n'
            )
            on_line(
                '{"type":"step_finish","part":{"reason":"done","tokens":{"input":1,"output":2,"reasoning":3,"total":6,"cache":{"write":4,"read":5}}}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: FakeSession(),
    )

    observer = CollectingObserver()

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
                observer=observer,
            )
        )

    assert result.returncode == 0
    completion_event = observer.events[-1]
    assert completion_event.event_type == "backend_completed"
    assert completion_event.returncode == 0
    assert completion_event.elapsed_seconds is not None
    assert completion_event.elapsed_seconds >= 0
    assert completion_event.final_report_present is True
    assert completion_event.output_path == tmp_path / "output.log"
    assert completion_event.total_usage is not None
    assert completion_event.total_usage.total_tokens == 6


def test_runner_stops_live_stage_token_budget_overrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observer = CollectingObserver()
    session = FakeStreamingSession(
        (
            '{"type":"step_finish","part":{"reason":"done","tokens":{"input":1,"output":2,"reasoning":3,"total":6,"cache":{"write":4,"read":5}}}}\n',
        )
    )
    recorded_decisions: list[BudgetDecision] = []
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(JeevesExit) as excinfo:
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                    live_budget=LiveBudgetContext(
                        budgets=BudgetConfig(max_stage_tokens=5, max_run_tokens=20),
                        prior_run_usage=UsageTotals(total_tokens=10),
                        record_budget_check=recorded_decisions.append,
                        run_id="run-1",
                        iteration_number=7,
                        issue_file=tmp_path / "147-issue.md",
                        issue_title="Enforce live token budgets during model stages",
                        stage_name="implementation",
                    ),
                )
            )

    assert excinfo.value.details.classification == "budget_exceeded"
    assert excinfo.value.details.backend_usage is not None
    assert excinfo.value.details.backend_usage.total_tokens == 6
    assert excinfo.value.details.backend_returncode == 130
    assert session.stop_calls == 1
    assert session.closed is True
    assert len(recorded_decisions) == 2
    assert recorded_decisions[0].scope == "run"
    assert recorded_decisions[0].status == "allowed"
    assert recorded_decisions[1].scope == "stage"
    assert recorded_decisions[1].status == "exceeded"
    assert [event.event_type for event in observer.events] == [
        "backend_step_finished",
        "budget_checked",
        "budget_checked",
        "backend_tokens_updated",
        "backend_completed",
    ]
    assert observer.events[-1].status == "failed"


def test_runner_stops_live_run_token_budget_overrun_with_prior_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeStreamingSession(
        (
            '{"type":"step_finish","part":{"reason":"done","tokens":{"input":1,"output":1,"reasoning":0,"total":6}}}\n',
        )
    )
    recorded_decisions: list[BudgetDecision] = []
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(JeevesExit):
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    live_budget=LiveBudgetContext(
                        budgets=BudgetConfig(max_run_tokens=10),
                        prior_run_usage=UsageTotals(total_tokens=5),
                        record_budget_check=recorded_decisions.append,
                        stage_name="implementation",
                    ),
                )
            )

    assert session.stop_calls == 1
    assert len(recorded_decisions) == 1
    assert recorded_decisions[0].scope == "run"
    assert recorded_decisions[0].status == "exceeded"
    assert recorded_decisions[0].observed == 11


def test_runner_stops_live_cost_budget_overrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeStreamingSession(
        (
            '{"type":"step_finish","part":{"reason":"done","tokens":{"input":1000000,"output":1000000,"reasoning":0,"total":2000000}}}\n',
        )
    )
    recorded_decisions: list[BudgetDecision] = []
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(JeevesExit):
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    live_budget=LiveBudgetContext(
                        budgets=BudgetConfig(
                            max_run_cost=3.5,
                            token_price_per_million=2.0,
                        ),
                        prior_run_usage=UsageTotals(),
                        record_budget_check=recorded_decisions.append,
                        stage_name="implementation",
                    ),
                )
            )

    assert session.stop_calls == 1
    assert len(recorded_decisions) == 1
    assert recorded_decisions[0].metric == "cost"
    assert recorded_decisions[0].status == "exceeded"
    assert recorded_decisions[0].observed == 4.0


def test_runner_skips_live_budget_stop_when_no_limit_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FakeStreamingSession(
        (
            '{"type":"text","part":{"type":"text","text":"Implemented issue: Done"}}\n',
            '{"type":"step_finish","part":{"reason":"done","tokens":{"input":1,"output":1,"reasoning":0,"total":2}}}\n',
        )
    )
    recorded_decisions: list[BudgetDecision] = []
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(iterations=1, debug=False, keep_temp=False),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        result = runner.run(
            AgentRequest(
                prompt="prompt",
                report_prefixes=("Implemented issue",),
                output_file=tmp_path / "output.log",
                live_budget=LiveBudgetContext(
                    budgets=BudgetConfig(max_stage_tokens=10, max_run_tokens=20),
                    prior_run_usage=UsageTotals(total_tokens=5),
                    record_budget_check=recorded_decisions.append,
                    stage_name="implementation",
                ),
            )
        )

    assert result.returncode == 0
    assert result.usage.total_tokens == 2
    assert session.stop_calls == 0
    assert [decision.status for decision in recorded_decisions] == [
        "allowed",
        "allowed",
    ]


def test_review_forbidden_bash_command_matches_configured_quality_gate() -> None:
    event = opencode_module.parse_opencode_event(
        "{"
        '"type":"tool_use","part":{"type":"tool_use","tool":"bash",'
        '"state":{"input":{"command":"poetry run pytest"}}}'
        "}\n"
    )

    assert event is not None
    assert _review_forbidden_bash_command(event, ("poetry run pytest",)) == (
        "configured quality-gate command"
    )


def test_review_forbidden_bash_command_matches_common_full_gate_command() -> None:
    event = opencode_module.parse_opencode_event(
        "{"
        '"type":"tool_use","part":{"type":"tool_use","tool":"bash",'
        '"state":{"input":{"command":"pytest tests/test_prompts.py"}}}'
        "}\n"
    )

    assert event is not None
    assert _review_forbidden_bash_command(event, ()) == (
        "common full quality-gate command"
    )


def test_review_forbidden_bash_command_allows_git_and_context_commands() -> None:
    allowed_commands = (
        "git diff --stat",
        "git status --short --branch",
        "git log --oneline -10",
    )

    for command in allowed_commands:
        event = opencode_module.parse_opencode_event(
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "type": "tool_use",
                        "tool": "bash",
                        "state": {"input": {"command": command}},
                    },
                }
            )
            + "\n"
        )
        assert event is not None
        assert _review_forbidden_bash_command(event, ("poetry run pytest",)) is None


def test_implementation_forbidden_bash_command_matches_configured_quality_gate(
) -> None:
    event = opencode_module.parse_opencode_event(
        "{"
        '"type":"tool_use","part":{"type":"tool_use","tool":"bash",'
        '"state":{"input":{"command":"poetry run pytest"}}}'
        "}\n"
    )

    assert event is not None
    assert _implementation_forbidden_bash_command(event, ("poetry run pytest",)) == (
        "configured quality-gate command"
    )


@pytest.mark.parametrize(
    ("command", "expected_reason"),
    [
        ("pytest", "common full quality-gate command"),
        ("pytest --maxfail 1", "common full quality-gate command"),
        ("pytest --maxfail=1", "common full quality-gate command"),
        ("pytest --cov jeeves_core", "common full quality-gate command"),
        ("poetry run pytest --cov=jeeves_core", "common full quality-gate command"),
        ("poetry run pytest -q", "common full quality-gate command"),
        (
            "poetry run ruff check --config ruff.toml .",
            "common full quality-gate command",
        ),
        ("poetry run mypy --config-file mypy.ini", "common full quality-gate command"),
        ("npm test", "common full quality-gate command"),
        ("npm run build", "common full quality-gate command"),
    ],
)
def test_implementation_forbidden_bash_command_matches_common_full_gate_command(
    command: str, expected_reason: str
) -> None:
    event = opencode_module.parse_opencode_event(
        json.dumps(
            {
                "type": "tool_use",
                "part": {
                    "type": "tool_use",
                    "tool": "bash",
                    "state": {"input": {"command": command}},
                },
            }
        )
        + "\n"
    )

    assert event is not None
    assert _implementation_forbidden_bash_command(event, ()) == expected_reason


@pytest.mark.parametrize(
    "command",
    [
        (
            "pytest tests/test_prompts.py::"
            "test_implementation_prompt_allows_targeted_checks"
        ),
        "pytest --maxfail 1 tests/test_prompts.py::"
        "test_implementation_prompt_allows_targeted_checks",
        "poetry run pytest tests/test_prompts.py -k targeted",
        "ruff check tests/test_prompts.py",
        "poetry run mypy tests/test_prompts.py",
    ],
)
def test_implementation_forbidden_bash_command_allows_targeted_checks(
    command: str,
) -> None:
    event = opencode_module.parse_opencode_event(
        json.dumps(
            {
                "type": "tool_use",
                "part": {
                    "type": "tool_use",
                    "tool": "bash",
                    "state": {"input": {"command": command}},
                },
            }
        )
        + "\n"
    )

    assert event is not None
    assert _implementation_forbidden_bash_command(event, ("poetry run pytest",)) is None


def test_runner_stops_review_when_model_invokes_forbidden_quality_gate_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observer = CollectingObserver()
    session = FakeStreamingSession(
        (
            "{"
            '"type":"tool_use","part":{"type":"tool_use","tool":"bash",'
            '"state":{"input":{"command":"poetry run pytest"}}}'
            "}\n",
        )
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
                quality_gates=("poetry run pytest",),
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(JeevesExit) as excinfo:
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Reviewed issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                    live_budget=LiveBudgetContext(
                        budgets=BudgetConfig(),
                        prior_run_usage=UsageTotals(),
                        record_budget_check=lambda _decision: None,
                        issue_title="Forbid review from rerunning quality gates",
                        stage_name="review",
                    ),
                )
            )

    assert excinfo.value.details.classification == "validation_failed"
    assert (
        excinfo.value.details.message
        == "review invoked forbidden configured quality-gate command: poetry run pytest"
    )
    assert session.stop_calls == 1
    assert session.closed is True
    assert observer.events[-1].event_type == "backend_completed"
    assert observer.events[-1].status == "failed"


def test_runner_stops_impl_when_model_invokes_forbidden_quality_gate_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observer = CollectingObserver()
    session = FakeStreamingSession(
        (
            "{"
            '"type":"tool_use","part":{"type":"tool_use","tool":"bash",'
            '"state":{"status":"failed","input":{"command":"poetry run pytest"}}}'
            "}\n",
        )
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: session,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=False,
                keep_temp=False,
                quality_gates=("poetry run pytest",),
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(JeevesExit) as excinfo:
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                    live_budget=LiveBudgetContext(
                        budgets=BudgetConfig(),
                        prior_run_usage=UsageTotals(),
                        record_budget_check=lambda _decision: None,
                        issue_title=(
                            "Forbid implementation from rerunning quality gates"
                        ),
                        stage_name="implementation",
                    ),
                )
            )

    assert excinfo.value.details.classification == "validation_failed"
    assert (
        excinfo.value.details.message
        == "implementation invoked forbidden configured quality-gate command: "
        "poetry run pytest. Use targeted checks only while diagnosing this failure."
    )
    assert session.stop_calls == 1
    assert session.closed is True
    assert observer.events[-1].event_type == "backend_completed"
    assert observer.events[-1].status == "failed"


def test_runner_routes_debug_header_through_observer_when_terminal_output_is_suppressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FakeRenderer:
        is_tty = False
        stream_name = "stdout"

        def __enter__(self) -> "FakeRenderer":
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def update(self, _message: str) -> None:
            return None

    class FakeSession:
        def stream_output(self, on_line: object, _output_file: Path) -> None:
            assert callable(on_line)
            on_line(
                '{"type":"text","part":{"type":"text",'
                '"text":"Implemented issue: Done"}}\n'
            )

        def wait(self) -> int:
            return 0

        def stop(self) -> None:
            raise AssertionError("stop should not be called")

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.LiveMessageRenderer", FakeRenderer
    )
    monkeypatch.setattr(
        "jeeves_core.execution.agent.opencode.PtyProcessSession.start",
        lambda _command, env=None: FakeSession(),
    )

    observer = CollectingObserver()

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = OpenCodeRunner(
            RuntimeConfig(
                iterations=1,
                debug=True,
                keep_temp=False,
            ),
            OpenCodeConfig(model="openai/gpt-5.4"),
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with suppress_terminal_output():
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                    observer=observer,
                )
            )

    output = capsys.readouterr()
    debug_messages = [
        event.message
        for event in observer.events
        if event.event_type == "backend_debug" and event.message is not None
    ]
    assert output.out == ""
    assert debug_messages[0].startswith("cwd=")
    assert "opencode_server=http://127.0.0.1:4321" in debug_messages
    assert "streaming events..." in debug_messages
