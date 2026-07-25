from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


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


def format_report(
    report: str,
    usage_totals: UsageTotals,
    elapsed_seconds: float,
    line_formatter: Callable[[str], str] | None = None,
) -> str:
    formatter = line_formatter or (lambda line: line)
    return "\n".join(
        [
            report,
            formatter(f"Token spend: {usage_totals.summary()}"),
            formatter(f"Elapsed: {elapsed_seconds:.2f}s"),
        ]
    )
