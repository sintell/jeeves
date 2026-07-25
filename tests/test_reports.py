from __future__ import annotations

from jeeves_core.reports import UsageTotals, format_report


def test_format_report_includes_report_usage_and_elapsed_lines() -> None:
    usage = UsageTotals(total_tokens=12, input_tokens=5, output_tokens=7)
    token_line = (
        "Token spend: total=12 input=5 output=7 reasoning=0 "
        "cache_write=0 cache_read=0"
    )

    report = format_report("Implemented issue: Example", usage, 1.234)

    assert report == "\n".join(
        [
            "Implemented issue: Example",
            token_line,
            "Elapsed: 1.23s",
        ]
    )


def test_format_report_uses_optional_line_formatter() -> None:
    usage = UsageTotals()
    token_line = (
        "TOKEN SPEND: TOTAL=0 INPUT=0 OUTPUT=0 REASONING=0 "
        "CACHE_WRITE=0 CACHE_READ=0"
    )

    report = format_report(
        "Reviewed issue: Example",
        usage,
        2.0,
        line_formatter=str.upper,
    )

    assert report == "\n".join(
        [
            "Reviewed issue: Example",
            token_line,
            "ELAPSED: 2.00S",
        ]
    )
