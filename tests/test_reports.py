from __future__ import annotations

from collections.abc import Callable

import pytest

from jeeves_core.core.reports import (
    ImplementationReport,
    ReportParseError,
    ReportValidationError,
    ReviewReport,
    UsageTotals,
    extract_report_block,
    format_report,
    parse_implementation_report,
    parse_review_report,
    validate_implementation_report,
    validate_review_report,
)


def test_format_report_includes_report_usage_and_elapsed_lines() -> None:
    usage = UsageTotals(total_tokens=12, input_tokens=5, output_tokens=7)
    token_line = (
        "Token spend: total=12 input=5 output=7 reasoning=0 cache_write=0 cache_read=0"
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
        "TOKEN SPEND: TOTAL=0 INPUT=0 OUTPUT=0 REASONING=0 CACHE_WRITE=0 CACHE_READ=0"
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


def test_validate_implementation_report_accepts_matching_context() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Example",
            branch="feature/report-parser",
            commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Example",
        branch="feature/report-parser",
        commit="abc123",
    )


def test_validate_implementation_report_accepts_issue_number_prefix() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Issue 31: Add dry-run planning mode",
            branch="feature/report-parser",
            commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Add dry-run planning mode",
        branch="feature/report-parser",
        commit="abc123",
    )


def test_validate_implementation_report_accepts_unambiguous_short_commit() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Example",
            branch="feature/report-parser",
            commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Example",
        branch="feature/report-parser",
        commit="abc123def456",
        resolve_commit=lambda commit: {
            "abc123": "abc123def456",
            "abc123def456": "abc123def456",
        }.get(commit),
    )


def test_validate_implementation_report_accepts_backtick_wrapped_commit() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Example",
            branch="feature/report-parser",
            commit="`abc123`",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Example",
        branch="feature/report-parser",
        commit="abc123",
    )


def test_validate_implementation_report_skips_branch_match_for_detached_head() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Example",
            branch="feature/report-parser",
            commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Example",
        branch="",
        commit="abc123",
    )


def test_validate_implementation_report_accepts_backtick_wrapped_branch() -> None:
    validate_implementation_report(
        ImplementationReport(
            issue_title="Example",
            branch="`feature/report-parser`",
            commit="abc123",
            quality_gates="pytest",
            assumptions="none",
            follow_up="none",
        ),
        issue_title="Example",
        branch="feature/report-parser",
        commit="abc123",
    )


@pytest.mark.parametrize(
    ("report", "expected_error"),
    [
        (
            ImplementationReport(
                issue_title="Wrong",
                branch="feature/report-parser",
                commit="abc123",
                quality_gates="pytest",
                assumptions="none",
                follow_up="none",
            ),
            (
                "implementation final report Implemented issue mismatch: "
                "expected 'Example', got 'Wrong'"
            ),
        ),
    ],
)
def test_validate_implementation_report_rejects_context_mismatch(
    report: ImplementationReport,
    expected_error: str,
) -> None:
    with pytest.raises(ReportValidationError, match=expected_error):
        validate_implementation_report(
            report,
            issue_title="Example",
            branch="feature/report-parser",
            commit="abc123",
        )


def test_validate_implementation_report_rejects_commit_resolving_to_other_commit() -> (
    None
):
    report = ImplementationReport(
        issue_title="Example",
        branch="feature/report-parser",
        commit="def456",
        quality_gates="pytest",
        assumptions="none",
        follow_up="none",
    )

    with pytest.raises(
        ReportValidationError,
        match=(
            "implementation final report Commit mismatch: expected "
            "'abc123', got 'def456'"
        ),
    ):
        validate_implementation_report(
            report,
            issue_title="Example",
            branch="feature/report-parser",
            commit="abc123",
            resolve_commit=lambda commit: {"abc123": "abc123", "def456": "def456"}.get(
                commit
            ),
        )


def test_validate_review_report_accepts_matching_context() -> None:
    validate_review_report(
        ReviewReport(
            issue_title="Example",
            reviewed_commit="abc123",
            findings="none",
            review_notes="none",
        ),
        issue_title="Example",
        commit="abc123",
    )


def test_validate_review_report_accepts_issue_number_prefix() -> None:
    validate_review_report(
        ReviewReport(
            issue_title="Issue 31: Add dry-run planning mode",
            reviewed_commit="abc123",
            findings="none",
            review_notes="none",
        ),
        issue_title="Add dry-run planning mode",
        commit="abc123",
    )


@pytest.mark.parametrize(
    ("report", "expected_error"),
    [
        (
            ReviewReport(
                issue_title="Wrong",
                reviewed_commit="abc123",
                findings="none",
                review_notes="none",
            ),
            (
                "review final report Reviewed issue mismatch: expected "
                "'Example', got 'Wrong'"
            ),
        ),
    ],
)
def test_validate_review_report_rejects_context_mismatch(
    report: ReviewReport, expected_error: str
) -> None:
    with pytest.raises(ReportValidationError, match=expected_error):
        validate_review_report(report, issue_title="Example", commit="abc123")


def test_validate_review_report_accepts_unambiguous_short_commit() -> None:
    validate_review_report(
        ReviewReport(
            issue_title="Example",
            reviewed_commit="abc123",
            findings="none",
            review_notes="none",
        ),
        issue_title="Example",
        commit="abc123def456",
        resolve_commit=lambda commit: {
            "abc123": "abc123def456",
            "abc123def456": "abc123def456",
        }.get(commit),
    )


def test_validate_review_report_accepts_backtick_wrapped_commit() -> None:
    validate_review_report(
        ReviewReport(
            issue_title="Example",
            reviewed_commit="`abc123`",
            findings="none",
            review_notes="none",
        ),
        issue_title="Example",
        commit="abc123",
    )
