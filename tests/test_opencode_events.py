from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from jeeves_core.reports import UsageTotals

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
JEEVES_SPEC = importlib.util.spec_from_file_location("jeeves", ROOT / "jeeves.py")
assert JEEVES_SPEC is not None
assert JEEVES_SPEC.loader is not None
jeeves = importlib.util.module_from_spec(JEEVES_SPEC)
sys.modules.setdefault("jeeves", jeeves)
JEEVES_SPEC.loader.exec_module(jeeves)

OpenCodeEvent = jeeves.OpenCodeEvent
describe_opencode_output_line = jeeves.describe_opencode_output_line
event_live_message = jeeves.event_live_message
event_report = jeeves.event_report
parse_opencode_event = jeeves.parse_opencode_event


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
        part={"type": "text", "text": "RESULT: final answer"},
        json_line="{}",
    )

    assert event_report(event, ("Final report:", "RESULT:")) == "RESULT: final answer"
    assert event_report(event, ("Summary:",)) is None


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
        "{\"type\":\"tool_use\",\"part\":{\"type\":\"tool_use\","
        "\"tool\":\"bash\",\"title\":\"Run tests\"}}\n"
    )

    assert summary == "event=tool_use part=tool_use tool=bash title='Run tests'"


def test_describe_opencode_output_line_summarizes_raw_lines() -> None:
    assert describe_opencode_output_line("plain output\n") == "raw len=12"
