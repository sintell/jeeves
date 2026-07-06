#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


def int_value(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value)
    return 0


def usage() -> None:
    print(
        f"Usage: {Path(sys.argv[0]).name} <issues.md> <instruction-file> <iterations>",
        file=sys.stderr,
    )


def die(message: str) -> None:
    print(f"jeeves: {message}", file=sys.stderr)
    raise SystemExit(1)


def is_positive_integer(value: str) -> bool:
    return value.isdigit() and int(value) > 0


def append_log_line(log_file: Path, line: str) -> None:
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(f"{line}\n")


def append_log_block(log_file: Path, label: str, block: str) -> None:
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(f"[{label}]\n{block}\n")


@dataclass
class UsageTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0

    def add_event(self, tokens: dict[str, object]) -> None:
        cache = tokens.get("cache")
        cache_dict = cache if isinstance(cache, dict) else {}
        self.input_tokens += int_value(tokens.get("input"))
        self.output_tokens += int_value(tokens.get("output"))
        self.reasoning_tokens += int_value(tokens.get("reasoning"))
        self.total_tokens += int_value(tokens.get("total"))
        self.cache_write_tokens += int_value(cache_dict.get("write"))
        self.cache_read_tokens += int_value(cache_dict.get("read"))

    def summary(self) -> str:
        return (
            "total={total} input={input} output={output} reasoning={reasoning} "
            "cache_write={cache_write} cache_read={cache_read}"
        ).format(
            total=self.total_tokens,
            input=self.input_tokens,
            output=self.output_tokens,
            reasoning=self.reasoning_tokens,
            cache_write=self.cache_write_tokens,
            cache_read=self.cache_read_tokens,
        )


def log_opencode_output(
    output_file: Path, log_file: Path
) -> tuple[str | None, UsageTotals]:
    report: str | None = None
    usage = UsageTotals()

    with output_file.open(encoding="utf-8") as handle:
        for raw_line in handle:
            json_line = raw_line.rstrip("\n")

            try:
                payload = json.loads(json_line)
            except json.JSONDecodeError:
                append_log_line(log_file, f"[raw] {json_line}")
                continue

            event_type = payload.get("type", "")
            part = payload.get("part") if isinstance(payload.get("part"), dict) else {}

            if event_type == "text":
                text = part.get("text") or ""
                if not text:
                    continue
                append_log_block(log_file, "text", text)
                if text.startswith("Implemented issue"):
                    report = text
            elif event_type == "tool_use":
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
                append_log_line(log_file, f"[tool_use] {summary}")
            elif event_type == "step_start":
                append_log_line(log_file, "[step_start] step started")
            elif event_type == "step_finish":
                reason = part.get("reason") or "unknown"
                append_log_line(log_file, f"[step_finish] reason: {reason}")
                tokens = part.get("tokens")
                if isinstance(tokens, dict):
                    usage.add_event(tokens)
            else:
                append_log_line(log_file, f"[{event_type}] {json_line}")

    return report, usage


def extract_next_issue(issues_file: Path) -> str | None:
    lines = issues_file.read_text(encoding="utf-8").splitlines(keepends=True)

    current: list[str] = []
    in_issue = False
    in_acceptance = False
    has_open_acceptance = False

    def finish_section() -> str | None:
        if in_issue and has_open_acceptance:
            return "".join(current)
        return None

    for line in lines:
        if line.startswith("## Issue ") and ":" in line:
            section = finish_section()
            if section:
                return section

            current = [line]
            in_issue = True
            in_acceptance = False
            has_open_acceptance = False
            continue

        if not in_issue:
            continue

        current.append(line)

        if line.startswith("- **Acceptance criteria**:"):
            in_acceptance = True
            continue

        if line.startswith("- **") and not line.startswith(
            "- **Acceptance criteria**:"
        ):
            in_acceptance = False

        if in_acceptance and "- [ ]" in line:
            has_open_acceptance = True

    return finish_section()


def build_prompt(instruction_file: Path, issues_file: Path, issue_text: str) -> str:
    instructions = instruction_file.read_text(encoding="utf-8")
    return "\n".join(
        [
            "You are running one iteration of the jeeves task loop.",
            "Handle exactly one issue/task from the issue section below.",
            "Use the provided task-handling instructions as the controlling instructions.",
            "If the task is completed, update the issue file with Results and completed acceptance criteria as appropriate.",
            f"Issue file path: {issues_file}",
            "",
            "Task-handling instructions:",
            "",
            instructions.rstrip("\n"),
            "",
            "Issue section to handle:",
            "",
            issue_text.rstrip("\n"),
            "",
        ]
    )


def format_report(
    report: str,
    usage_totals: UsageTotals,
    elapsed_seconds: float,
    temp_dir: Path,
) -> str:
    return "\n".join(
        [
            report,
            f"Token spend: {usage_totals.summary()}",
            f"Elapsed: {elapsed_seconds:.2f}s",
            f"Temp dir: {temp_dir}",
        ]
    )


def main() -> int:
    if len(sys.argv) != 4:
        usage()
        return 2

    issues_file = Path(sys.argv[1])
    instruction_file = Path(sys.argv[2])
    iterations = sys.argv[3]

    if not issues_file.is_file() or not os.access(issues_file, os.R_OK):
        die(f"issues file is not readable: {issues_file}")
    if not instruction_file.is_file() or not os.access(instruction_file, os.R_OK):
        die(f"instruction file is not readable: {instruction_file}")
    if not is_positive_integer(iterations):
        die("iterations must be a positive integer")
    if shutil.which("opencode") is None:
        die("opencode is not available on PATH")

    iteration_count = int(iterations)
    log_file = Path.cwd() / "jeeves.log"
    completed = 0

    with tempfile.TemporaryDirectory(prefix="jeeves.") as tmp_dir_name:
        tmp_dir = Path(tmp_dir_name)
        output_tmp = tmp_dir / "opencode.output"

        while completed < iteration_count:
            issue_text = extract_next_issue(issues_file)
            if issue_text is None:
                print(
                    f"jeeves: no incomplete issues found in {issues_file}",
                    file=sys.stderr,
                )
                break

            issue_title = issue_text.splitlines()[0]
            print(issue_title)

            prompt = build_prompt(instruction_file, issues_file, issue_text)

            append_log_line(
                log_file, f"=== Iteration {completed + 1}/{iteration_count} ==="
            )
            append_log_line(log_file, f"Issue: {issue_title}")
            append_log_line(log_file, f"Temp dir: {tmp_dir}")

            started_at = time.monotonic()
            result = subprocess.run(
                [
                    "opencode",
                    "run",
                    "--model",
                    "openai/gpt-5.4",
                    "--format",
                    "json",
                    prompt,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            output_tmp.write_text(result.stdout, encoding="utf-8")
            elapsed_seconds = time.monotonic() - started_at

            report, usage_totals = log_opencode_output(output_tmp, log_file)
            if result.returncode != 0:
                die(f"opencode run failed while handling: {issue_title}")
            if report is None:
                die(
                    f"opencode did not return a final report starting with 'Implemented issue' for: {issue_title}"
                )
            final_report = format_report(
                report,
                usage_totals,
                elapsed_seconds,
                tmp_dir,
            )

            print(final_report)

            append_log_line(log_file, f"Token usage: {usage_totals.summary()}")
            append_log_line(log_file, f"Elapsed: {elapsed_seconds:.2f}s")

            completed += 1

    append_log_line(log_file, f"Completed iterations: {completed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
