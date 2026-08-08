from pathlib import Path

import pytest

from jeeves_core.core.observer import AgentTodoItem
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.agent.events import (
    OpenCodeEvent,
    describe_opencode_output_line,
    event_bash_command,
    event_live_message,
    event_openai_phase,
    event_part_type,
    event_report,
    event_text,
    event_thought_message,
    event_title,
    event_todos,
    event_tool,
    is_text_event,
    is_thinking_text_part,
    log_opencode_event,
    parse_opencode_event,
)
from jeeves_core.persistence.runlog import LogWriter


def test_parse_opencode_event_returns_event_for_valid_json() -> None:
    event = parse_opencode_event(
        '{"type":"text","part":{"type":"text","text":"live update"}}\n'
    )

    assert event == OpenCodeEvent(
        event_type="text",
        part={"type": "text", "text": "live update"},
        json_line='{"type":"text","part":{"type":"text","text":"live update"}}',
    )


def test_parse_opencode_event_returns_none_for_invalid_json() -> None:
    assert parse_opencode_event("not json\n") is None


@pytest.mark.parametrize("raw_line", ["[]\n", '"x"\n', "null\n"])
def test_parse_opencode_event_raises_for_valid_non_object_json(raw_line: str) -> None:
    with pytest.raises(AttributeError):
        parse_opencode_event(raw_line)


def test_event_report_uses_configurable_prefixes() -> None:
    event = OpenCodeEvent(
        event_type="text",
        part={"type": "text", "text": "noise\nRESULT: final answer\nBranch: test"},
        json_line="{}",
    )

    assert event_report(event, ("Final report:", "RESULT:")) == (
        "RESULT: final answer\nBranch: test"
    )
    assert event_report(event, ("Summary:",)) is None


def test_event_accessors_normalize_missing_fields() -> None:
    event = OpenCodeEvent(event_type="tool_use", part={}, json_line="{}")

    assert event_part_type(event) == ""
    assert event_text(event) == ""
    assert event_tool(event) == ""
    assert event_title(event) == ""
    assert event_openai_phase(event) == ""
    assert is_text_event(event) is False


def test_event_accessors_ignore_non_dict_metadata() -> None:
    event = OpenCodeEvent(
        event_type="text",
        part={"type": "text", "text": "live", "metadata": "bad"},
        json_line="{}",
    )

    assert event_text(event) == "live"
    assert event_openai_phase(event) == ""
    assert is_text_event(event) is True


def test_event_accessors_read_tool_title_and_openai_phase() -> None:
    event = OpenCodeEvent(
        event_type="tool_use",
        part={
            "type": "tool_use",
            "tool": "bash",
            "title": "Run tests",
            "metadata": {"openai": {"phase": "reasoning"}},
        },
        json_line="{}",
    )

    assert event_part_type(event) == "tool_use"
    assert event_tool(event) == "bash"
    assert event_title(event) == "Run tests"
    assert event_openai_phase(event) == "reasoning"


def test_event_bash_command_reads_state_input_command() -> None:
    event = OpenCodeEvent(
        event_type="tool_use",
        part={
            "type": "tool_use",
            "tool": "bash",
            "state": {"input": {"command": "git diff --stat"}},
        },
        json_line="{}",
    )

    assert event_bash_command(event) == "git diff --stat"


def test_event_todos_normalizes_todowrite_payload_from_structured_input() -> None:
    event = OpenCodeEvent(
        event_type="tool_use",
        part={
            "type": "tool_use",
            "tool": "todowrite",
            "input": {
                "todos": [
                    {
                        "content": "Plan update",
                        "status": "in_progress",
                        "priority": "high",
                    },
                    {
                        "content": "Run tests",
                        "status": "pending",
                    },
                    {"status": "completed", "priority": "low"},
                ]
            },
        },
        json_line="{}",
    )

    assert event_todos(event) == (
        AgentTodoItem(
            content="Plan update",
            status="in_progress",
            priority="high",
        ),
        AgentTodoItem(content="Run tests", status="pending", priority=None),
    )


def test_event_todos_reads_todowrite_payload_from_state_input() -> None:
    event = OpenCodeEvent(
        event_type="tool_use",
        part={
            "type": "tool",
            "tool": "todowrite",
            "state": {
                "status": "completed",
                "input": {
                    "todos": [
                        {
                            "content": "Inspect artifact log",
                            "status": "in_progress",
                            "priority": "high",
                        },
                        {
                            "content": "Patch event parser",
                            "status": "pending",
                            "priority": "medium",
                        },
                    ]
                },
            },
        },
        json_line="{}",
    )

    assert event_todos(event) == (
        AgentTodoItem(
            content="Inspect artifact log",
            status="in_progress",
            priority="high",
        ),
        AgentTodoItem(
            content="Patch event parser",
            status="pending",
            priority="medium",
        ),
    )


def test_event_todos_ignores_non_todowrite_tool_use() -> None:
    event = OpenCodeEvent(
        event_type="tool_use",
        part={"type": "tool_use", "tool": "bash", "input": {"todos": []}},
        json_line="{}",
    )

    assert event_todos(event) == ()


def test_is_thinking_text_part_handles_missing_openai_metadata() -> None:
    assert is_thinking_text_part({"type": "text", "metadata": {}}) is False


@pytest.mark.parametrize(
    ("part", "expected"),
    [
        ({"type": "text", "text": "show this"}, "show this"),
        ({"type": "thinking", "text": "hide this"}, None),
        (
            {
                "type": "text",
                "text": "hide reasoning",
                "metadata": {"openai": {"phase": "reasoning"}},
            },
            None,
        ),
    ],
)
def test_event_live_message_filters_thinking_and_reasoning_parts(
    part: dict[str, object], expected: str | None
) -> None:
    event = OpenCodeEvent(event_type="text", part=part, json_line="{}")

    assert event_live_message(event) == expected


@pytest.mark.parametrize(
    ("part", "expected"),
    [
        ({"type": "text", "text": "show this"}, None),
        ({"type": "thinking", "text": "hide this"}, "hide this"),
        (
            {
                "type": "text",
                "text": "hide reasoning",
                "metadata": {"openai": {"phase": "reasoning"}},
            },
            "hide reasoning",
        ),
    ],
)
def test_event_thought_message_only_returns_thinking_and_reasoning_parts(
    part: dict[str, object], expected: str | None
) -> None:
    event = OpenCodeEvent(event_type="text", part=part, json_line="{}")

    assert event_thought_message(event) == expected


def test_usage_totals_add_event_tracks_cache_tokens() -> None:
    usage = UsageTotals()

    usage.add_event(
        {
            "input": 11,
            "output": 7,
            "reasoning": 5,
            "total": 23,
            "cache": {"write": 3, "read": 2},
        }
    )

    assert usage.input_tokens == 11
    assert usage.output_tokens == 7
    assert usage.reasoning_tokens == 5
    assert usage.total_tokens == 23
    assert usage.cache_write_tokens == 3
    assert usage.cache_read_tokens == 2


def test_usage_totals_add_event_accumulates_across_multiple_events() -> None:
    usage = UsageTotals()

    usage.add_event(
        {
            "input": 11,
            "output": 7,
            "reasoning": 5,
            "total": 23,
            "cache": {"write": 3, "read": 2},
        }
    )
    usage.add_event(
        {
            "input": 2,
            "output": 13,
            "reasoning": 0,
            "total": 15,
            "cache": {"write": 1, "read": 4},
        }
    )

    assert usage.input_tokens == 13
    assert usage.output_tokens == 20
    assert usage.reasoning_tokens == 5
    assert usage.total_tokens == 38
    assert usage.cache_write_tokens == 4
    assert usage.cache_read_tokens == 6


def test_describe_opencode_output_line_summarizes_event_fields() -> None:
    summary = describe_opencode_output_line(
        '{"type":"tool_use","part":{"type":"tool_use",'
        '"tool":"bash","title":"Run tests"}}\n'
    )

    assert summary == "event=tool_use part=tool_use tool=bash title='Run tests'"


def test_describe_opencode_output_line_includes_reasoning_phase() -> None:
    summary = describe_opencode_output_line(
        '{"type":"text","part":{"type":"text","text":"hide reasoning",'
        '"metadata":{"openai":{"phase":"reasoning"}}}}\n'
    )

    assert summary == (
        "event=text part=text phase=reasoning text_len=14 text_preview='hide reasoning'"
    )


def test_describe_opencode_output_line_preserves_non_string_text_visibility() -> None:
    summary = describe_opencode_output_line(
        '{"type":"text","part":{"type":"text","text":123}}\n'
    )

    assert summary == "event=text part=text text_len=3 text_preview='123'"


@pytest.mark.parametrize(
    ("raw_line", "expected"),
    [
        ('{"type":"text","part":{"type":"text","text":0}}\n', "0"),
        ('{"type":"text","part":{"type":"text","text":false}}\n', "False"),
    ],
)
def test_describe_opencode_output_line_preserves_falsy_non_string_text_visibility(
    raw_line: str, expected: str
) -> None:
    summary = describe_opencode_output_line(raw_line)

    assert summary == (
        f"event=text part=text text_len={len(expected)} text_preview={expected!r}"
    )


def test_log_opencode_event_preserves_non_string_text_visibility(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "run.log"
    usage = UsageTotals()
    event = OpenCodeEvent(
        event_type="text",
        part={"type": "text", "text": 123},
        json_line="{}",
    )

    with LogWriter(log_path) as log:
        log_opencode_event(log, event, usage)

    assert log_path.read_text(encoding="utf-8") == "[text]\n123\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [(0, "0"), (False, "False")],
)
def test_log_opencode_event_preserves_falsy_non_string_text_visibility(
    tmp_path: Path, text: object, expected: str
) -> None:
    log_path = tmp_path / "run.log"
    usage = UsageTotals()
    event = OpenCodeEvent(
        event_type="text",
        part={"type": "text", "text": text},
        json_line="{}",
    )

    with LogWriter(log_path) as log:
        log_opencode_event(log, event, usage)

    assert log_path.read_text(encoding="utf-8") == f"[text]\n{expected}\n"


def test_describe_opencode_output_line_summarizes_raw_lines() -> None:
    assert describe_opencode_output_line("plain output\n") == "raw len=12"
