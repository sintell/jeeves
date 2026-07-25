from __future__ import annotations

import json
from dataclasses import dataclass

from jeeves_core.reports import UsageTotals, extract_report_block
from jeeves_core.runlog import LogWriter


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


def log_opencode_event(
    log: LogWriter, event: OpenCodeEvent, usage: UsageTotals
) -> None:
    part = event.part
    if is_text_event(event):
        text = event_text_preview(event)
        if not text:
            return
        log.block("text", text)
    elif event.event_type == "tool_use":
        tool = event_tool(event) or "unknown"
        title = event_title(event)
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
