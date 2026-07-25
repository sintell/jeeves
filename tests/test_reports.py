from __future__ import annotations

from collections.abc import Callable

import pytest

from jeeves_core.reports import (
    ImplementationReport,
    ReportParseError,
    ReviewReport,
    UsageTotals,
    extract_report_block,
    format_report,
    parse_implementation_report,
    parse_review_report,
)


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


def test_extract_report_block_skips_unrelated_text_before_and_after() -> None:
    text = "\n".join(
        [
            "thinking out loud",
            "Implemented issue: Example",
            "Branch: feature/report-parser",
            "Commit: abc123",
            "Quality gates: pytest, ruff, mypy",
            "Assumptions: none",
            "Follow-up: none",
            "extra trailing line",
        ]
    )

    assert extract_report_block(text, ("Implemented issue",)) == "\n".join(
        [
            "Implemented issue: Example",
            "Branch: feature/report-parser",
            "Commit: abc123",
            "Quality gates: pytest, ruff, mypy",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )


def test_parse_implementation_report_returns_structured_fields() -> None:
    report = "\n".join(
        [
            "Implemented issue: Example",
            "Branch: feature/report-parser",
            "Commit: abc123",
            (
                "Quality gates: poetry run pytest; poetry run ruff check .; "
                "poetry run mypy"
            ),
            "Assumptions: none",
            "Follow-up: none",
        ]
    )

    assert parse_implementation_report(report) == ImplementationReport(
        issue_title="Example",
        branch="feature/report-parser",
        commit="abc123",
        quality_gates="poetry run pytest; poetry run ruff check .; poetry run mypy",
        assumptions="none",
        follow_up="none",
    )


def test_parse_review_report_returns_structured_fields() -> None:
    report = "\n".join(
        [
            "Reviewed issue: Example",
            "Commit: def456",
            "Findings: none",
            "Review notes: none",
        ]
    )

    assert parse_review_report(report) == ReviewReport(
        issue_title="Example",
        reviewed_commit="def456",
        findings="none",
        review_notes="none",
    )


@pytest.mark.parametrize(
    ("parser", "report", "expected_error"),
    [
        (
            parse_implementation_report,
            "\n".join(
                [
                    "Implemented issue: Example",
                    "Branch: feature/report-parser",
                    "Quality gates: pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "implementation final report missing required field: Commit",
        ),
        (
            parse_review_report,
            "\n".join(
                [
                    "Reviewed issue: Example",
                    "Commit: def456",
                    "Review notes: none",
                ]
            ),
            "review final report missing required field: Findings",
        ),
    ],
)
def test_parse_report_errors_name_stage_and_missing_field(
    parser: Callable[[str], object], report: str, expected_error: str
) -> None:
    with pytest.raises(ReportParseError, match=expected_error):
        parser(report)
