from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from jeeves_core.core.observer import AgentTodoItem
from jeeves_core.core.reports import UsageTotals, extract_report_block
from jeeves_core.persistence.runlog import LogWriter


def event_part_type(event: OpenCodeEvent) -> str:
    return str(event.part.get("type") or "")


def event_text(event: OpenCodeEvent) -> str:
    text = event.part.get("text")
    return text if isinstance(text, str) else ""


def event_text_preview(event: OpenCodeEvent) -> str:
    text = event.part.get("text")
    if text is None:
        return ""
    return text if isinstance(text, str) else str(text)


def event_tool(event: OpenCodeEvent) -> str:
    return str(event.part.get("tool") or "")


def event_title(event: OpenCodeEvent) -> str:
    return str(event.part.get("title") or "")


def event_tool_status(event: OpenCodeEvent) -> str:
    state = event.part.get("state")
    if not isinstance(state, dict):
        return ""
    return str(state.get("status") or "")


def event_bash_command(event: OpenCodeEvent) -> str:
    if event.event_type != "tool_use" or event_tool(event) != "bash":
        return ""

    state = _mapping_value(event.part.get("state"))
    candidate_mappings = (
        event.part,
        _mapping_value(event.part.get("input")),
        _mapping_value(event.part.get("arguments")),
        _mapping_value(event.part.get("payload")),
        state,
        _mapping_value(state.get("input")),
        _mapping_value(state.get("metadata")),
    )
    for mapping in candidate_mappings:
        command = mapping.get("command")
        if isinstance(command, str) and command:
            return command
    return ""


def _mapping_value(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _normalize_todos(value: object) -> tuple[AgentTodoItem, ...]:
    if not isinstance(value, list):
        return ()

    items: list[AgentTodoItem] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content:
            continue
        status = item.get("status")
        priority = item.get("priority")
        items.append(
            AgentTodoItem(
                content=content,
                status=status if isinstance(status, str) else None,
                priority=priority if isinstance(priority, str) else None,
            )
        )
    return tuple(items)


def event_todos(event: OpenCodeEvent) -> tuple[AgentTodoItem, ...]:
    if event.event_type != "tool_use" or event_tool(event) != "todowrite":
        return ()

    state = _mapping_value(event.part.get("state"))
    candidate_mappings = (
        event.part,
        state,
        _mapping_value(event.part.get("input")),
        _mapping_value(event.part.get("arguments")),
        _mapping_value(event.part.get("payload")),
        _mapping_value(state.get("input")),
        _mapping_value(state.get("metadata")),
    )
    for mapping in candidate_mappings:
        todos = _normalize_todos(mapping.get("todos"))
        if todos or "todos" in mapping:
            return todos
    return ()


def event_step_reason(event: OpenCodeEvent) -> str:
    return str(event.part.get("reason") or "")


def event_tokens(event: OpenCodeEvent) -> dict[str, object]:
    tokens = event.part.get("tokens")
    return tokens if isinstance(tokens, dict) else {}


def event_openai_phase(event: OpenCodeEvent) -> str:
    metadata = event.part.get("metadata")
    if not isinstance(metadata, dict):
        return ""

    openai_metadata = metadata.get("openai")
    if not isinstance(openai_metadata, dict):
        return ""

    return str(openai_metadata.get("phase") or "")


def is_text_event(event: OpenCodeEvent) -> bool:
    return event.event_type == "text"


def is_thinking_event(event: OpenCodeEvent) -> bool:
    return event_openai_phase(event).lower() in {"thinking", "reasoning"} or (
        event_part_type(event).lower() == "thinking"
    )


def is_thinking_text_part(part: dict[str, object]) -> bool:
    return is_thinking_event(OpenCodeEvent(event_type="text", part=part, json_line=""))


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
    if not is_text_event(event):
        return None

    text = event_text(event)
    return extract_report_block(text, report_prefixes) if text else None


def event_live_message(event: OpenCodeEvent) -> str | None:
    if not is_text_event(event):
        return None

    text = event_text(event)
    if not text or is_thinking_event(event):
        return None
    return text


def event_thought_message(event: OpenCodeEvent) -> str | None:
    if not is_text_event(event) or not is_thinking_event(event):
        return None

    text = event_text(event)
    return text or None


def log_opencode_event(
    log: LogWriter, event: OpenCodeEvent, usage: UsageTotals
) -> None:
    if is_text_event(event):
        text = event_text_preview(event)
        if not text:
            return
        log.block("text", text)
    elif event.event_type == "tool_use":
        tool = event_tool(event) or "unknown"
        title = event_title(event)
        status = event_tool_status(event)

        summary = str(tool)
        if title:
            summary = f"{summary}: {title}"
        if status:
            summary = f"{summary} (status: {status})"
        log.line(f"[tool_use] {summary}")
    elif event.event_type == "step_start":
        log.line("[step_start] step started")
    elif event.event_type == "step_finish":
        reason = event_step_reason(event) or "unknown"
        log.line(f"[step_finish] reason: {reason}")
        tokens = event_tokens(event)
        if tokens:
            usage.add_event(tokens)
    else:
        log.line(f"[{event.event_type}] {event.json_line}")


def _assistant_text_payload(event: OpenCodeEvent) -> dict[str, object] | None:
    text = event_live_message(event)
    if text is None:
        return None
    first_line = text.splitlines()[0] if text.splitlines() else text
    return {
        "summary": first_line[:200],
        "line_count": len(text.splitlines()) or 1,
        "text_length": len(text),
    }


def timeline_entries_for_event(
    event: OpenCodeEvent,
) -> list[tuple[str, dict[str, object]]]:
    entries: list[tuple[str, dict[str, object]]] = []
    assistant_payload = _assistant_text_payload(event)
    if assistant_payload is not None:
        entries.append(("assistant_text", assistant_payload))

    if event.event_type == "tool_use":
        tool_name = event_tool(event) or "unknown"
        payload: dict[str, object] = {
            "tool": tool_name,
            "title": event_title(event) or None,
            "status": event_tool_status(event) or None,
        }
        if tool_name == "todowrite":
            payload["todos"] = [
                {
                    "content": todo.content,
                    "status": todo.status,
                    "priority": todo.priority,
                }
                for todo in event_todos(event)
            ]
        entries.append(
            (
                "tool_use",
                payload,
            )
        )

    if event.event_type == "step_finish":
        tokens = event_tokens(event)
        if tokens:
            usage = UsageTotals()
            usage.add_event(tokens)
            entries.append(
                (
                    "token_usage",
                    {
                        "reason": event_step_reason(event) or "unknown",
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                        "reasoning_tokens": usage.reasoning_tokens,
                        "total_tokens": usage.total_tokens,
                        "cache_write_tokens": usage.cache_write_tokens,
                        "cache_read_tokens": usage.cache_read_tokens,
                    },
                )
            )

    return entries


def process_opencode_output_line(
    raw_line: str,
    log: LogWriter,
    usage: UsageTotals,
    report_prefixes: tuple[str, ...],
    timeline_event_recorder: Callable[[str, dict[str, object]], None] | None = None,
) -> tuple[str | None, str | None]:
    event = parse_opencode_event(raw_line)
    if event is None:
        json_line = raw_line.rstrip("\n")
        log.line(f"[raw] {json_line}")
        return None, None

    log_opencode_event(log, event, usage)
    if timeline_event_recorder is not None:
        for event_type, payload in timeline_entries_for_event(event):
            timeline_event_recorder(event_type, payload)
    return event_report(event, report_prefixes), event_live_message(event)


def describe_opencode_output_line(raw_line: str) -> str:
    event = parse_opencode_event(raw_line)
    if event is None:
        json_line = raw_line.rstrip("\n")
        return f"raw len={len(json_line)}"

    part_type = event_part_type(event)
    text = event_text_preview(event)
    title = event_title(event)
    tool = event_tool(event)
    phase = event_openai_phase(event)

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
