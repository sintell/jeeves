from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

FIELD_LINE_RE = re.compile(r"^(?P<label>[A-Za-z][A-Za-z -]+): (?P<value>.*)$")
ISSUE_TITLE_PREFIX_RE = re.compile(r"^(?:#+\s*)?Issue\s+\d+:\s*(?P<title>.+)$")
CommitResolver = Callable[[str], str | None]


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

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> UsageTotals:
        return cls(
            input_tokens=int_value(data.get("input_tokens")),
            output_tokens=int_value(data.get("output_tokens")),
            reasoning_tokens=int_value(data.get("reasoning_tokens")),
            total_tokens=int_value(data.get("total_tokens")),
            cache_write_tokens=int_value(data.get("cache_write_tokens")),
            cache_read_tokens=int_value(data.get("cache_read_tokens")),
        )

    def __add__(self, other: UsageTotals) -> UsageTotals:
        return UsageTotals(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
        )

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


@dataclass(frozen=True)
class ImplementationReport:
    issue_title: str
    branch: str
    changed_files: str
    quality_gates: str
    assumptions: str
    follow_up: str
    commit: str | None = None


@dataclass(frozen=True)
class ReviewReport:
    issue_title: str
    base_commit: str
    findings: str
    review_notes: str
    legacy_commit_field: bool = False


class ReportParseError(ValueError):
    def __init__(self, stage: str, field: str) -> None:
        self.stage = stage
        self.field = field
        super().__init__(f"{stage} final report missing required field: {field}")


class ReportValidationError(ValueError):
    def __init__(self, stage: str, field: str, expected: str, actual: str) -> None:
        self.stage = stage
        self.field = field
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"{stage} final report {field} mismatch: "
            f"expected {expected!r}, got {actual!r}"
        )


def extract_report_block(text: str, report_prefixes: tuple[str, ...]) -> str | None:
    lines = text.splitlines()
    start_index: int | None = None

    for index, line in enumerate(lines):
        if line.startswith(report_prefixes):
            start_index = index
            break

    if start_index is None:
        return None

    report_lines = [lines[start_index]]
    for line in lines[start_index + 1 :]:
        if not line.strip():
            break
        if FIELD_LINE_RE.match(line) is None:
            break
        report_lines.append(line)

    return "\n".join(report_lines)


def _parse_required_fields(
    report: str,
    stage: str,
    required_fields: tuple[str, ...],
) -> dict[str, str]:
    values: dict[str, str] = {}

    for line in report.splitlines():
        match = FIELD_LINE_RE.match(line)
        if match is None:
            continue
        values[match.group("label")] = match.group("value")

    for field in required_fields:
        value = values.get(field)
        if value is None or not value.strip():
            raise ReportParseError(stage=stage, field=field)

    return values


def parse_implementation_report(report: str) -> ImplementationReport:
    values = _parse_required_fields(
        report,
        stage="implementation",
        required_fields=(
            "Implemented issue",
            "Branch",
            "Quality gates",
            "Assumptions",
            "Follow-up",
        ),
    )
    changed_files = values.get("Changed files") or values.get("Commit")
    if changed_files is None or not changed_files.strip():
        raise ReportParseError(stage="implementation", field="Changed files")
    return ImplementationReport(
        issue_title=values["Implemented issue"],
        branch=values["Branch"],
        changed_files=changed_files,
        quality_gates=values["Quality gates"],
        assumptions=values["Assumptions"],
        follow_up=values["Follow-up"],
        commit=values.get("Commit"),
    )


def parse_review_report(report: str) -> ReviewReport:
    values = _parse_required_fields(
        report,
        stage="review",
        required_fields=(
            "Reviewed issue",
            "Findings",
            "Review notes",
        ),
    )
    base_commit = values.get("Base commit") or values.get("Commit")
    if base_commit is None or not base_commit.strip():
        raise ReportParseError(stage="review", field="Base commit")
    return ReviewReport(
        issue_title=values["Reviewed issue"],
        base_commit=base_commit,
        findings=values["Findings"],
        review_notes=values["Review notes"],
        legacy_commit_field="Base commit" not in values and "Commit" in values,
    )


def _validate_field(stage: str, field: str, actual: str, expected: str) -> None:
    if _normalized_field_value(actual) != _normalized_field_value(expected):
        raise ReportValidationError(
            stage=stage,
            field=field,
            expected=expected,
            actual=actual,
        )


def _normalized_field_value(value: str) -> str:
    return value.strip().strip("`").strip()


def _normalized_issue_title(value: str) -> str:
    title = _normalized_field_value(value)
    match = ISSUE_TITLE_PREFIX_RE.match(title)
    if match is not None:
        return match.group("title").strip()
    return title


def _validate_issue_title_field(
    stage: str,
    field: str,
    actual: str,
    expected: str,
) -> None:
    if _normalized_issue_title(actual) != _normalized_issue_title(expected):
        raise ReportValidationError(
            stage=stage,
            field=field,
            expected=expected,
            actual=actual,
        )


def _validate_commit_field(
    stage: str,
    actual: str,
    expected: str,
    resolve_commit: CommitResolver | None,
) -> None:
    actual_commit = actual.strip().strip("`")
    expected_commit = expected.strip().strip("`")
    if actual_commit == expected_commit:
        return
    if resolve_commit is None:
        raise ReportValidationError(
            stage=stage,
            field="Commit",
            expected=expected_commit,
            actual=actual_commit,
        )

    resolved_actual = resolve_commit(actual_commit)
    resolved_expected = resolve_commit(expected_commit)
    if resolved_actual == resolved_expected and resolved_actual is not None:
        return

    raise ReportValidationError(
        stage=stage,
        field="Commit",
        expected=expected_commit,
        actual=actual_commit,
    )


def validate_implementation_report(
    report: ImplementationReport,
    *,
    issue_title: str,
    branch: str,
    resolve_commit: CommitResolver | None = None,
) -> None:
    del resolve_commit
    _validate_issue_title_field(
        "implementation",
        "Implemented issue",
        report.issue_title,
        issue_title,
    )
    if branch.strip():
        _validate_field("implementation", "Branch", report.branch, branch)
    if not report.changed_files.strip():
        raise ReportValidationError(
            stage="implementation",
            field="Changed files",
            expected="non-empty changed-file list or work summary",
            actual=report.changed_files,
        )


def validate_review_report(
    report: ReviewReport,
    *,
    issue_title: str,
    base_commit: str,
    resolve_commit: CommitResolver | None = None,
) -> None:
    _validate_issue_title_field(
        "review",
        "Reviewed issue",
        report.issue_title,
        issue_title,
    )
    _validate_commit_field("review", report.base_commit, base_commit, resolve_commit)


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
