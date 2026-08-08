from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from jeeves_core.core.reports import UsageTotals, int_value

from .stage_artifacts import StageArtifactStore


def _file_size(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _stringify(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _tool_name(payload: dict[str, object], part: dict[str, object]) -> str:
    for candidate in (part.get("tool"), payload.get("tool")):
        if isinstance(candidate, str) and candidate:
            return candidate
    return "unknown"


def _tool_title(payload: dict[str, object], part: dict[str, object], tool: str) -> str:
    for candidate in (part.get("title"), payload.get("title")):
        if isinstance(candidate, str) and candidate:
            return candidate
    state = _mapping(part.get("state"))
    tool_input = _mapping(state.get("input"))
    if tool == "bash":
        command = tool_input.get("command")
        if isinstance(command, str) and command:
            return command
    if tool == "read":
        file_path = tool_input.get("filePath")
        if isinstance(file_path, str) and file_path:
            return file_path
    if tool == "grep":
        pattern = tool_input.get("pattern")
        if isinstance(pattern, str) and pattern:
            return pattern
    return ""


def _tool_output_text(payload: dict[str, object], part: dict[str, object]) -> str:
    state = _mapping(part.get("state"))
    metadata = _mapping(state.get("metadata"))
    candidates = (
        state.get("output"),
        part.get("output"),
        metadata.get("output"),
        payload.get("output"),
    )
    for candidate in candidates:
        text = _stringify(candidate)
        if text:
            return text
    return ""


def _event_part(payload: dict[str, object]) -> dict[str, object]:
    part = payload.get("part")
    return part if isinstance(part, dict) else {}


def _float_value(value: object) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return 0.0


def _event_tokens(
    payload: dict[str, object], part: dict[str, object]
) -> dict[str, object]:
    for candidate in (part.get("tokens"), payload.get("tokens")):
        if isinstance(candidate, dict):
            return candidate
    return {}


def build_stage_usage_summary(
    *, stage_name: str, prompt_path: Path | None, output_path: Path | None
) -> dict[str, object]:
    usage = UsageTotals()
    tool_counts: Counter[str] = Counter()
    tool_output_chars: Counter[str] = Counter()
    tool_examples: dict[str, str] = {}
    total_steps = 0
    malformed_line_count = 0
    step_finish_without_tokens = 0
    max_step_tokens = 0

    if output_path is not None and output_path.exists():
        with output_path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                json_line = raw_line.rstrip("\n")
                try:
                    payload = json.loads(json_line)
                except json.JSONDecodeError:
                    malformed_line_count += 1
                    continue
                if not isinstance(payload, dict):
                    malformed_line_count += 1
                    continue
                event_type = str(payload.get("type") or "")
                part = _event_part(payload)
                if event_type == "step_finish":
                    total_steps += 1
                    tokens = _event_tokens(payload, part)
                    if tokens:
                        usage.add_event(tokens)
                        max_step_tokens = max(
                            max_step_tokens, int_value(tokens.get("total"))
                        )
                    else:
                        step_finish_without_tokens += 1
                elif event_type == "tool_use":
                    tool = _tool_name(payload, part)
                    tool_counts[tool] += 1
                    output_text = _tool_output_text(payload, part)
                    if output_text:
                        tool_output_chars[tool] += len(output_text)
                        tool_examples.setdefault(tool, _tool_title(payload, part, tool))

    top_tool_output_contributors = [
        {
            "tool": tool,
            "output_characters": output_characters,
            "call_count": tool_counts[tool],
            "example_title": tool_examples.get(tool) or None,
        }
        for tool, output_characters in sorted(
            tool_output_chars.items(), key=lambda item: (-item[1], item[0])
        )[:5]
    ]
    largest_tool_output_source = (
        str(top_tool_output_contributors[0]["tool"])
        if top_tool_output_contributors
        else None
    )
    cache_read_share = (
        round((usage.cache_read_tokens / usage.total_tokens) * 100, 2)
        if usage.total_tokens
        else 0.0
    )
    return {
        "stage_name": stage_name,
        "prompt_byte_count": _file_size(prompt_path),
        "output_byte_count": _file_size(output_path),
        "total_steps": total_steps,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "total_tokens": usage.total_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_read_share_percent": cache_read_share,
        "max_step_tokens": max_step_tokens,
        "tool_counts": dict(sorted(tool_counts.items())),
        "tool_output_characters": dict(sorted(tool_output_chars.items())),
        "top_tool_output_contributors": top_tool_output_contributors,
        "largest_tool_output_source": largest_tool_output_source,
        "malformed_line_count": malformed_line_count,
        "step_finish_without_tokens": step_finish_without_tokens,
    }


def render_stage_usage_summary_markdown(summary: dict[str, object]) -> str:
    tool_counts = summary.get("tool_counts")
    tool_counts_text = "none"
    if isinstance(tool_counts, dict) and tool_counts:
        tool_counts_text = ", ".join(
            f"{tool} x{count}" for tool, count in tool_counts.items()
        )
    contributors = summary.get("top_tool_output_contributors")
    top_contributors_text = "none"
    if isinstance(contributors, list) and contributors:
        items: list[str] = []
        for entry in contributors:
            if not isinstance(entry, dict):
                continue
            tool = str(entry.get("tool") or "unknown")
            chars = int_value(entry.get("output_characters"))
            items.append(f"{tool} {chars} chars")
        if items:
            top_contributors_text = ", ".join(items)
    notes: list[str] = []
    malformed_line_count = int_value(summary.get("malformed_line_count"))
    if malformed_line_count:
        notes.append(f"{malformed_line_count} malformed raw line(s)")
    step_finish_without_tokens = int_value(summary.get("step_finish_without_tokens"))
    if step_finish_without_tokens:
        notes.append(
            f"{step_finish_without_tokens} step_finish event(s) missing tokens"
        )
    notes_text = "; ".join(notes) if notes else "none"
    return "\n".join(
        [
            "# Usage Summary",
            "",
            f"- Stage: `{summary.get('stage_name') or 'unknown'}`",
            f"- Steps: {int_value(summary.get('total_steps'))}",
            (
                "- Tokens: "
                f"total={int_value(summary.get('total_tokens'))} "
                f"input={int_value(summary.get('input_tokens'))} "
                f"output={int_value(summary.get('output_tokens'))} "
                f"reasoning={int_value(summary.get('reasoning_tokens'))} "
                f"cache-read={int_value(summary.get('cache_read_tokens'))} "
                f"cache-write={int_value(summary.get('cache_write_tokens'))}"
            ),
            (
                "- Largest token step: "
                f"{int_value(summary.get('max_step_tokens'))} tokens"
            ),
            (
                "- Artifact sizes: "
                f"prompt={int_value(summary.get('prompt_byte_count'))}B "
                f"output={int_value(summary.get('output_byte_count'))}B"
            ),
            (
                "- Cache-read share: "
                f"{_float_value(summary.get('cache_read_share_percent')):.2f}%"
            ),
            f"- Tool calls: {tool_counts_text}",
            f"- Top tool output: {top_contributors_text}",
            f"- Parser notes: {notes_text}",
            "",
        ]
    )


def write_stage_usage_summary(
    *,
    store: StageArtifactStore,
    stage_name: str,
    prompt_path: Path | None,
    output_path: Path | None,
) -> tuple[dict[str, object], Path, Path]:
    summary = build_stage_usage_summary(
        stage_name=stage_name,
        prompt_path=prompt_path,
        output_path=output_path,
    )
    json_path = store.write_json("usage-summary.json", summary, atomic=True)
    markdown_path = store.write_text(
        "usage-summary.md",
        render_stage_usage_summary_markdown(summary),
        atomic=True,
    )
    return summary, json_path, markdown_path


def read_stage_usage_summary(path: Path | None) -> dict[str, object] | None:
    if path is None or not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def format_stage_usage_summary_log_line(summary: dict[str, object]) -> str:
    stage_name = str(summary.get("stage_name") or "stage")
    largest_tool = summary.get("largest_tool_output_source") or "none"
    return (
        f"{stage_name.capitalize()} usage diagnostics: "
        f"steps={int_value(summary.get('total_steps'))} "
        f"total={int_value(summary.get('total_tokens'))} "
        "cache_read_share="
        f"{_float_value(summary.get('cache_read_share_percent')):.2f}% "
        f"largest_tool_output={largest_tool} "
        f"summary=usage-summary.json"
    )
