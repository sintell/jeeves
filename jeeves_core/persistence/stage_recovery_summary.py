from __future__ import annotations

import json
from pathlib import Path

from jeeves_core.core.reports import int_value

from .stage_artifacts import StageArtifactStore
from .stage_usage_summary import read_stage_usage_summary


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _string_value(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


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
        return _string_value(tool_input.get("command")) or ""
    if tool == "read":
        return _string_value(tool_input.get("filePath")) or ""
    if tool == "grep":
        return _string_value(tool_input.get("pattern")) or ""
    return ""


def _notable_tool_events(output_path: Path | None) -> list[dict[str, object]]:
    if output_path is None or not output_path.exists():
        return []
    events: list[dict[str, object]] = []
    with output_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            try:
                payload = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or payload.get("type") != "tool_use":
                continue
            part = _mapping(payload.get("part"))
            state = _mapping(part.get("state"))
            status = _string_value(state.get("status"))
            if status not in {"failed", "interrupted", "cancelled"}:
                continue
            tool = _tool_name(payload, part)
            title = _tool_title(payload, part, tool)
            entry: dict[str, object] = {"status": status, "tool": tool}
            if title:
                entry["title"] = title
            events.append(entry)
            if len(events) >= 5:
                break
    return events


def _token_usage(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    return {
        "input_tokens": int_value(value.get("input_tokens")),
        "output_tokens": int_value(value.get("output_tokens")),
        "reasoning_tokens": int_value(value.get("reasoning_tokens")),
        "total_tokens": int_value(value.get("total_tokens")),
        "cache_write_tokens": int_value(value.get("cache_write_tokens")),
        "cache_read_tokens": int_value(value.get("cache_read_tokens")),
    }


def _token_usage_from_summary(summary: dict[str, object]) -> dict[str, int] | None:
    if not summary:
        return None
    return {
        "input_tokens": int_value(summary.get("input_tokens")),
        "output_tokens": int_value(summary.get("output_tokens")),
        "reasoning_tokens": int_value(summary.get("reasoning_tokens")),
        "total_tokens": int_value(summary.get("total_tokens")),
        "cache_write_tokens": int_value(summary.get("cache_write_tokens")),
        "cache_read_tokens": int_value(summary.get("cache_read_tokens")),
    }


def _related_quality_gate_summaries(
    results: tuple[dict[str, object], ...],
) -> list[dict[str, object]]:
    summaries: list[dict[str, object]] = []
    for result in results:
        summaries.append(
            {
                "command": result.get("command"),
                "status": result.get("status"),
                "exit_code": result.get("exit_code"),
                "summary_json_path": result.get("summary_json_path"),
                "summary_markdown_path": result.get("summary_markdown_path"),
                "stdout_path": result.get("stdout_path"),
                "stderr_path": result.get("stderr_path"),
            }
        )
    return summaries


def build_stage_recovery_summary(
    *,
    stage_name: str,
    stage_entry: dict[str, object],
    usage_summary_path: Path | None,
    output_path: Path | None,
    related_quality_gate_results: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    usage_summary = read_stage_usage_summary(usage_summary_path) or {}
    artifacts = stage_entry.get("artifacts")
    artifact_paths = dict(artifacts) if isinstance(artifacts, dict) else {}
    notable_failures = _notable_tool_events(output_path)
    failure_category = _string_value(stage_entry.get("failure_category"))
    failure_message = _string_value(stage_entry.get("failure_message"))
    if failure_category or failure_message:
        failure_entry: dict[str, object] = {"kind": "stage_failure"}
        if failure_category:
            failure_entry["failure_category"] = failure_category
        if failure_message:
            failure_entry["message"] = failure_message
        notable_failures.insert(0, failure_entry)
    token_usage = _token_usage(stage_entry.get("token_usage"))
    if token_usage is None:
        token_usage = _token_usage_from_summary(usage_summary)
    return {
        "stage_name": stage_name,
        "status": stage_entry.get("status"),
        "attempt_number": stage_entry.get("attempt_number"),
        "cycle_number": stage_entry.get("cycle_number"),
        "selected_model": stage_entry.get("selected_model"),
        "final_report_text": stage_entry.get("final_report_text"),
        "failure_category": stage_entry.get("failure_category"),
        "failure_message": stage_entry.get("failure_message"),
        "elapsed_time_seconds": stage_entry.get("elapsed_time_seconds"),
        "token_usage": token_usage,
        "largest_tool_output_source": usage_summary.get("largest_tool_output_source"),
        "top_tool_output_contributors": usage_summary.get(
            "top_tool_output_contributors", []
        ),
        "artifact_paths": artifact_paths,
        "quality_gate_summaries": _related_quality_gate_summaries(
            related_quality_gate_results
        ),
        "notable_failures": notable_failures[:5],
    }


def render_stage_recovery_summary_markdown(summary: dict[str, object]) -> str:
    token_usage = summary.get("token_usage")
    tokens_text = "unavailable"
    if isinstance(token_usage, dict):
        tokens_text = (
            f"total={int_value(token_usage.get('total_tokens'))} "
            f"input={int_value(token_usage.get('input_tokens'))} "
            f"output={int_value(token_usage.get('output_tokens'))} "
            f"reasoning={int_value(token_usage.get('reasoning_tokens'))}"
        )
    artifact_lines = ["- none"]
    artifact_paths = summary.get("artifact_paths")
    if isinstance(artifact_paths, dict) and artifact_paths:
        artifact_lines = [
            f"- `{name}`: `{path}`" for name, path in artifact_paths.items()
        ]
    quality_gate_lines = ["- none"]
    quality_gate_summaries = summary.get("quality_gate_summaries")
    if isinstance(quality_gate_summaries, list) and quality_gate_summaries:
        quality_gate_lines = []
        for entry in quality_gate_summaries:
            if not isinstance(entry, dict):
                continue
            quality_gate_lines.append(
                "- "
                f"`{entry.get('command') or 'unknown'}` "
                f"status={entry.get('status') or 'unknown'} "
                f"exit={int_value(entry.get('exit_code'))} "
                f"md=`{entry.get('summary_markdown_path') or 'none'}` "
                f"json=`{entry.get('summary_json_path') or 'none'}`"
            )
        if not quality_gate_lines:
            quality_gate_lines = ["- none"]
    failure_lines = ["- none"]
    notable_failures = summary.get("notable_failures")
    if isinstance(notable_failures, list) and notable_failures:
        failure_lines = []
        for entry in notable_failures:
            if not isinstance(entry, dict):
                continue
            if entry.get("kind") == "stage_failure":
                failure_lines.append(
                    "- "
                    f"stage failure: {entry.get('failure_category') or 'unknown'}"
                    + (
                        f" ({entry.get('message')})"
                        if entry.get("message")
                        else ""
                    )
                )
                continue
            title = f" title={entry.get('title')}" if entry.get("title") else ""
            failure_lines.append(
                "- "
                f"tool={entry.get('tool') or 'unknown'} "
                f"status={entry.get('status') or 'unknown'}{title}"
            )
        if not failure_lines:
            failure_lines = ["- none"]
    return "\n".join(
        [
            "# Recovery Summary",
            "",
            f"- Stage: `{summary.get('stage_name') or 'unknown'}`",
            f"- Status: `{summary.get('status') or 'unknown'}`",
            f"- Attempt: {int_value(summary.get('attempt_number'))}",
            f"- Cycle: {int_value(summary.get('cycle_number'))}",
            f"- Model: `{summary.get('selected_model') or 'unknown'}`",
            f"- Tokens: {tokens_text}",
            (
                "- Largest tool-output contributor: "
                f"`{summary.get('largest_tool_output_source') or 'none'}`"
            ),
            (
                "- Final report: available"
                if summary.get("final_report_text")
                else "- Final report: none"
            ),
            "",
            "## Key Artifacts",
            *artifact_lines,
            "",
            "## Quality Gate Summaries",
            *quality_gate_lines,
            "",
            "## Notable Failures Or Interruptions",
            *failure_lines,
            "",
        ]
    )


def write_stage_recovery_summary(
    *,
    store: StageArtifactStore,
    summary: dict[str, object],
) -> tuple[Path, Path]:
    json_path = store.write_json("recovery-summary.json", summary, atomic=True)
    markdown_path = store.write_text(
        "recovery-summary.md",
        render_stage_recovery_summary_markdown(summary),
        atomic=True,
    )
    return json_path, markdown_path
