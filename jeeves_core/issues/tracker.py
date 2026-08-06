from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.identity import (
    IssueProviderRef,
    local_issue_provider_ref,
    normalized_issue_file,
)
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockLease,
    IssueLockManager,
    IssueLockOwner,
)

TERMINAL_ISSUE_STATUSES = {
    "closed",
    "superseded",
    "cancelled",
    "rejected",
    "won't do",
    "wont do",
    "done",
}

NEXT_ISSUE_PRIORITY = "next"
IssueSectionFilter = Callable[[Path, "IssueSection"], bool]
ISSUE_HEADING_PATTERN = re.compile(r"^#{1,2}\s+Issue\s+(?P<native_id>[^:]+):")
SYNTHETIC_ACCEPTANCE_TEXT = "Resolve the issue described by the source ticket."
SYNTHETIC_ACCEPTANCE_LINE = f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"
ISSUE_WORKFILE_DIRECTORY = "issue-workfiles"
RESULTS_FIELD_PREFIX = "- **Results**:"
RESULTS_BLOCK_START = "<!-- jeeves:completion-report:start -->"
RESULTS_BLOCK_END = "<!-- jeeves:completion-report:end -->"


def _issue_ref_stable_key(
    provider_name: str, provider_source: str, native_issue_id: str
) -> str:
    return hashlib.sha256(
        f"{provider_name}\0{provider_source}\0{native_issue_id}".encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class IssueRef:
    provider_name: str
    provider_source: str
    native_issue_id: str
    stable_key: str
    display_ref: str
    local_file: Path | None = None

    @classmethod
    def create(
        cls,
        *,
        provider_name: str,
        provider_source: str,
        native_issue_id: str,
        display_ref: str,
        local_file: Path | None = None,
    ) -> IssueRef:
        normalized_local_file = None if local_file is None else local_file.resolve()
        return cls(
            provider_name=provider_name,
            provider_source=provider_source,
            native_issue_id=native_issue_id,
            stable_key=_issue_ref_stable_key(
                provider_name, provider_source, native_issue_id
            ),
            display_ref=display_ref,
            local_file=normalized_local_file,
        )

    @classmethod
    def for_local_markdown(
        cls,
        issue_file: Path,
        *,
        native_issue_id: str,
        display_ref: str | None = None,
    ) -> IssueRef:
        return cls.create(
            provider_name="local_markdown",
            provider_source=normalized_issue_file(issue_file),
            native_issue_id=native_issue_id,
            display_ref=display_ref or f"Issue {native_issue_id}",
            local_file=issue_file,
        )

    @classmethod
    def for_github(cls, repository: str, issue_number: int | str) -> IssueRef:
        native_issue_id = str(issue_number)
        return cls.create(
            provider_name="github",
            provider_source=repository,
            native_issue_id=native_issue_id,
            display_ref=f"#{native_issue_id}",
        )

    @classmethod
    def for_forgejo(cls, repository: str, issue_number: int | str) -> IssueRef:
        native_issue_id = str(issue_number)
        return cls.create(
            provider_name="forgejo",
            provider_source=repository,
            native_issue_id=native_issue_id,
            display_ref=f"#{native_issue_id}",
        )

    @classmethod
    def for_jira(cls, site: str, issue_key: str) -> IssueRef:
        return cls.create(
            provider_name="jira",
            provider_source=site,
            native_issue_id=issue_key,
            display_ref=issue_key,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> IssueRef:
        provider_name = data.get("provider_name")
        provider_source = data.get("provider_source")
        native_issue_id = data.get("native_issue_id")
        display_ref = data.get("display_ref")
        local_file_value = data.get("local_file")
        stable_key = data.get("stable_key")
        if not all(
            isinstance(value, str) and value
            for value in (
                provider_name,
                provider_source,
                native_issue_id,
                display_ref,
            )
        ):
            raise ValueError("issue ref payload missing required string fields")
        if local_file_value is not None and not isinstance(local_file_value, str):
            raise ValueError("issue ref local_file must be string or null")
        typed_provider_name = cast(str, provider_name)
        typed_provider_source = cast(str, provider_source)
        typed_native_issue_id = cast(str, native_issue_id)
        typed_display_ref = cast(str, display_ref)
        issue_ref = cls.create(
            provider_name=typed_provider_name,
            provider_source=typed_provider_source,
            native_issue_id=typed_native_issue_id,
            display_ref=typed_display_ref,
            local_file=(None if local_file_value is None else Path(local_file_value)),
        )
        if stable_key is not None:
            if not isinstance(stable_key, str) or stable_key != issue_ref.stable_key:
                raise ValueError("issue ref stable_key does not match identity fields")
        return issue_ref

    def to_dict(self) -> dict[str, str | None]:
        return {
            "provider_name": self.provider_name,
            "provider_source": self.provider_source,
            "native_issue_id": self.native_issue_id,
            "stable_key": self.stable_key,
            "display_ref": self.display_ref,
            "local_file": None if self.local_file is None else str(self.local_file),
        }

    @property
    def is_local(self) -> bool:
        return self.local_file is not None


class IssueProvider(Protocol):
    def list_issues(self, *, limit: int | None = None) -> tuple[IssueTask, ...]: ...

    def claim_issue(self) -> IssueTask | None: ...

    def completion_labels(self, issue: IssueTask) -> tuple[str, ...]: ...

    def materialize(self, issue: IssueTask) -> IssueWorkContext: ...

    def reload(self, issue_ref: IssueRef) -> IssueTask | None: ...

    def describe(self) -> str: ...


@dataclass(frozen=True)
class IssueClaimResult:
    status: Literal["claimed", "unavailable"]
    reason: str | None = None


@dataclass(frozen=True)
class IssueLifecycleError(Exception):
    classification: str
    message: str


@dataclass(frozen=True)
class CompletionPublication:
    task_key: str
    implementation_commit: str
    quality_gates: str
    assumptions: str
    follow_up: str
    review_findings: str
    review_notes: str

    @property
    def marker(self) -> str:
        return completion_publication_marker(self.task_key)


def _default_issue_claim() -> IssueClaimResult:
    return IssueClaimResult(status="claimed")


def _default_issue_complete() -> None:
    return None


def _default_issue_publish_result(_publication: CompletionPublication) -> None:
    return None


@dataclass(frozen=True)
class IssueLifecycle:
    claim: Callable[[], IssueClaimResult] = _default_issue_claim
    complete: Callable[[], None] = _default_issue_complete
    publish_result: Callable[[CompletionPublication], None] = (
        _default_issue_publish_result
    )


def completion_publication_marker(task_key: str) -> str:
    return f"<!-- jeeves:completion-report task={task_key} -->"


def render_completion_publication(publication: CompletionPublication) -> str:
    lines = [
        publication.marker,
        "Jeeves completion report",
        "",
        f"- Implementation commit: `{publication.implementation_commit}`",
        f"- Quality gates: {publication.quality_gates}",
        f"- Assumptions: {publication.assumptions}",
        f"- Follow-up: {publication.follow_up}",
        f"- Review findings: {publication.review_findings}",
        f"- Review notes: {publication.review_notes}",
    ]
    return "\n".join(lines)


def publish_local_issue_result(
    issue_file: Path,
    *,
    issue_heading: str,
    publication: CompletionPublication,
) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    updated_text = update_issue_results_block(
        issue_text,
        issue_heading=issue_heading,
        managed_result=render_completion_publication(publication),
    )
    issue_file.write_text(updated_text, encoding="utf-8")


def update_issue_results_block(
    issue_text: str,
    *,
    issue_heading: str,
    managed_result: str,
) -> str:
    lines = issue_text.splitlines(keepends=True)
    section_start: int | None = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        stripped = line.rstrip("\n")
        if stripped == issue_heading:
            section_start = index
            continue
        if section_start is not None and is_issue_heading(line):
            section_end = index
            break
    if section_start is None:
        raise ValueError(f"issue heading not found: {issue_heading}")

    results_index: int | None = None
    next_field_index: int | None = None
    acceptance_index: int | None = None
    for index in range(section_start + 1, section_end):
        line = lines[index]
        if line.startswith(RESULTS_FIELD_PREFIX):
            results_index = index
            continue
        if line.startswith("- **Acceptance criteria**:") and acceptance_index is None:
            acceptance_index = index
        if results_index is not None and line.startswith("- **"):
            next_field_index = index
            break

    if results_index is None:
        insert_at = acceptance_index if acceptance_index is not None else section_end
        lines.insert(insert_at, RESULTS_FIELD_PREFIX + "\n")
        results_index = insert_at
        section_end += 1
        next_field_index = (
            acceptance_index + 1 if acceptance_index is not None else section_end
        )

    if next_field_index is None:
        next_field_index = section_end

    managed_block = _indented_results_block(managed_result)
    body_start = results_index + 1
    body_end = next_field_index
    body_lines = lines[body_start:body_end]
    block_start_index: int | None = None
    block_end_index: int | None = None
    for offset, line in enumerate(body_lines):
        stripped = line.strip()
        if stripped == RESULTS_BLOCK_START:
            block_start_index = offset
        if stripped == RESULTS_BLOCK_END:
            block_end_index = offset
            break
    if block_start_index is not None and block_end_index is not None:
        body_lines = (
            body_lines[:block_start_index]
            + managed_block
            + body_lines[block_end_index + 1 :]
        )
    else:
        body_lines = managed_block + body_lines
    lines[body_start:body_end] = body_lines
    return "".join(lines)


def _indented_results_block(text: str) -> list[str]:
    block_lines = [f"  {RESULTS_BLOCK_START}\n"]
    for line in text.splitlines():
        block_lines.append(f"  {line}\n" if line else "\n")
    block_lines.append(f"  {RESULTS_BLOCK_END}\n")
    return block_lines


@dataclass(frozen=True)
class RemoteLabelPolicy:
    required_labels: tuple[str, ...] = ()
    claim_label: str | None = None
    done_label: str | None = None

    def matches(self, labels: tuple[str, ...] | list[str] | set[str]) -> bool:
        normalized = {label.strip() for label in labels if label.strip()}
        return (
            all(label in normalized for label in self.required_labels)
            and (self.claim_label is None or self.claim_label not in normalized)
            and (self.done_label is None or self.done_label not in normalized)
        )


@dataclass(frozen=True)
class IssueSelection:
    issue_file: Path
    text: str
    task: IssueTask | None = None
    work_context: IssueWorkContext | None = None
    lock: IssueLockLease | None = None
    ref: "LocalMarkdownIssueRef | None" = None
    issue_ref: IssueProviderRef | None = None
    source_url: str | None = None
    lifecycle: IssueLifecycle = IssueLifecycle()
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None


def remote_issue_matches_labels(
    labels: tuple[str, ...] | list[str] | set[str],
    *,
    required_labels: tuple[str, ...] = (),
    claim_label: str | None = None,
    done_label: str | None = None,
) -> bool:
    return RemoteLabelPolicy(
        required_labels=required_labels,
        claim_label=claim_label,
        done_label=done_label,
    ).matches(labels)


@dataclass(frozen=True)
class AcceptanceCriterionItem:
    text: str
    checked: bool


AcceptanceCriterionKind = Literal["implementation", "review_note", "closeout"]
AcceptanceCriterionOrigin = Literal[
    "issue_markdown", "provider_materialized", "model_update", "legacy_manifest"
]
AcceptanceCriterionState = Literal["active", "dropped"]


@dataclass(frozen=True)
class AcceptanceCriterionRecord:
    id: str
    text: str
    checked: bool
    kind: AcceptanceCriterionKind
    origin: AcceptanceCriterionOrigin
    state: AcceptanceCriterionState = "active"


@dataclass(frozen=True)
class AcceptanceCriteriaSummary:
    total_count: int
    completed_count: int
    open_count: int
    open_review_note_count: int
    items: tuple[AcceptanceCriterionItem, ...] = ()


def _acceptance_kind(
    text: str, *, issue_status: str | None = None
) -> AcceptanceCriterionKind:
    if text.startswith("[Review note]"):
        return "review_note"
    if issue_status is not None and is_terminal_issue_status(issue_status):
        return "closeout"
    return "implementation"


def acceptance_origin_for_provider_type(
    issue_provider_type: str | None,
) -> AcceptanceCriterionOrigin:
    if issue_provider_type == "local":
        return "issue_markdown"
    return "provider_materialized"


def _next_acceptance_record_id(
    existing_records: tuple[AcceptanceCriterionRecord, ...],
) -> str:
    max_number = 0
    for record in existing_records:
        prefix, separator, suffix = record.id.partition("-")
        if prefix != "ac" or separator != "-" or not suffix.isdigit():
            continue
        max_number = max(max_number, int(suffix))
    return f"ac-{max_number + 1:04d}"


def acceptance_criteria_items_from_mapping_list(
    value: object,
) -> tuple[AcceptanceCriterionItem, ...]:
    if not isinstance(value, list):
        return ()
    items: list[AcceptanceCriterionItem] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        checked = item.get("checked")
        if not isinstance(text, str) or not isinstance(checked, bool):
            continue
        items.append(AcceptanceCriterionItem(text=text, checked=checked))
    return tuple(items)


def acceptance_criteria_records_from_mapping_list(
    value: object,
) -> tuple[AcceptanceCriterionRecord, ...]:
    if not isinstance(value, list):
        return ()
    records: list[AcceptanceCriterionRecord] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        record_id = item.get("id")
        text = item.get("text")
        checked = item.get("checked")
        kind = item.get("kind")
        origin = item.get("origin")
        state = item.get("state", "active")
        if not isinstance(record_id, str) or not record_id:
            continue
        if not isinstance(text, str) or not isinstance(checked, bool):
            continue
        if kind not in {"implementation", "review_note", "closeout"}:
            continue
        if origin not in {
            "issue_markdown",
            "provider_materialized",
            "model_update",
            "legacy_manifest",
        }:
            continue
        if state not in {"active", "dropped"}:
            continue
        records.append(
            AcceptanceCriterionRecord(
                id=record_id,
                text=text,
                checked=checked,
                kind=cast(AcceptanceCriterionKind, kind),
                origin=cast(AcceptanceCriterionOrigin, origin),
                state=cast(AcceptanceCriterionState, state),
            )
        )
    return tuple(records)


def bootstrap_acceptance_criteria_records(
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
    *,
    origin: AcceptanceCriterionOrigin,
    issue_status: str | None = None,
) -> tuple[AcceptanceCriterionRecord, ...]:
    records: list[AcceptanceCriterionRecord] = []
    for item in acceptance_criteria_items:
        records.append(
            AcceptanceCriterionRecord(
                id=_next_acceptance_record_id(tuple(records)),
                text=item.text,
                checked=item.checked,
                kind=_acceptance_kind(item.text, issue_status=issue_status),
                origin=origin,
            )
        )
    return tuple(records)


def active_acceptance_criteria_items(
    records: tuple[AcceptanceCriterionRecord, ...],
) -> tuple[AcceptanceCriterionItem, ...]:
    return tuple(
        AcceptanceCriterionItem(text=record.text, checked=record.checked)
        for record in records
        if record.state == "active"
    )


def add_acceptance_criterion_record(
    existing_records: tuple[AcceptanceCriterionRecord, ...],
    *,
    text: str,
    issue_status: str | None = None,
) -> tuple[AcceptanceCriterionRecord, ...]:
    normalized_text = text.strip()
    if not normalized_text:
        raise ValueError("acceptance criterion text must be non-empty")
    return (
        *existing_records,
        AcceptanceCriterionRecord(
            id=_next_acceptance_record_id(existing_records),
            text=normalized_text,
            checked=False,
            kind=_acceptance_kind(normalized_text, issue_status=issue_status),
            origin="model_update",
        ),
    )


def update_acceptance_criterion_record(
    existing_records: tuple[AcceptanceCriterionRecord, ...],
    criterion_id: str,
    *,
    checked: bool | None = None,
    state: AcceptanceCriterionState | None = None,
) -> tuple[AcceptanceCriterionRecord, ...]:
    updated_records: list[AcceptanceCriterionRecord] = []
    found = False
    for record in existing_records:
        if record.id != criterion_id:
            updated_records.append(record)
            continue
        found = True
        updated_records.append(
            AcceptanceCriterionRecord(
                id=record.id,
                text=record.text,
                checked=record.checked if checked is None else checked,
                kind=record.kind,
                origin=record.origin,
                state=record.state if state is None else state,
            )
        )
    if not found:
        raise ValueError(f"acceptance criterion not found: {criterion_id}")
    return tuple(updated_records)


def manifest_acceptance_criteria_records(
    acceptance_state: object,
    *,
    compatibility_items: object = (),
    issue_provider_type: str | None = None,
    issue_status: str | None = None,
) -> tuple[AcceptanceCriterionRecord, ...]:
    records = acceptance_criteria_records_from_mapping_list(acceptance_state)
    if records:
        return records
    return bootstrap_acceptance_criteria_records(
        acceptance_criteria_items_from_mapping_list(compatibility_items),
        origin=(
            "legacy_manifest"
            if compatibility_items != ()
            else acceptance_origin_for_provider_type(issue_provider_type)
        ),
        issue_status=issue_status,
    )


def reconcile_acceptance_criteria_records(
    existing_records: tuple[AcceptanceCriterionRecord, ...],
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
    *,
    issue_status: str | None = None,
    previous_source_items: tuple[AcceptanceCriterionItem, ...] | None = None,
) -> tuple[AcceptanceCriterionRecord, ...]:
    if not existing_records:
        return bootstrap_acceptance_criteria_records(
            acceptance_criteria_items,
            origin="model_update",
            issue_status=issue_status,
        )

    if previous_source_items is None:
        previous_source_items = ()

    previous_counts: dict[tuple[str, bool], int] = {}
    previous_text_counts: dict[str, int] = {}
    current_text_counts: dict[str, int] = {}
    unchanged_source_keys: set[tuple[str, int]] = set()
    for item in previous_source_items:
        pair = (item.text, item.checked)
        previous_counts[pair] = previous_counts.get(pair, 0) + 1
        previous_text_counts[item.text] = previous_text_counts.get(item.text, 0) + 1
    for item in acceptance_criteria_items:
        current_text_counts[item.text] = current_text_counts.get(item.text, 0) + 1
    current_counts: dict[str, int] = {}
    matched_ids: set[str] = set()
    reconciled: list[AcceptanceCriterionRecord] = []
    records_by_id = {record.id: record for record in existing_records}
    ordered_records = list(existing_records)
    source_records_by_text: dict[str, list[AcceptanceCriterionRecord]] = {}
    for record in existing_records:
        if record.origin == "model_update":
            continue
        source_records_by_text.setdefault(record.text, []).append(record)

    def candidate_priority(
        record: AcceptanceCriterionRecord,
        item: AcceptanceCriterionItem,
    ) -> tuple[int, int]:
        text_count_shrinks = previous_text_counts.get(
            item.text, 0
        ) > current_text_counts.get(item.text, 0)
        if record.origin != "model_update":
            checked_rank = 0 if record.checked == item.checked else 1
            state_rank = 0 if record.state == "active" else 1
            if text_count_shrinks:
                return (checked_rank, state_rank)
            return (state_rank, checked_rank)
        else:
            state_rank = 2 if record.state == "active" else 3
            checked_rank = 0 if record.checked == item.checked else 1
            return (state_rank, checked_rank)

    for item in acceptance_criteria_items:
        current_counts[item.text] = current_counts.get(item.text, 0) + 1
        source_key = (item.text, current_counts[item.text])
        pair = (item.text, item.checked)
        matched_previous_count = previous_counts.get(pair, 0)
        if matched_previous_count >= source_key[1]:
            unchanged_source_keys.add(source_key)
        matched_record: AcceptanceCriterionRecord | None = None
        for record in ordered_records:
            if record.id in matched_ids or record.text != item.text:
                continue
            if matched_record is None or candidate_priority(
                record, item
            ) < candidate_priority(matched_record, item):
                matched_record = record
        if matched_record is None:
            matched_record = AcceptanceCriterionRecord(
                id=_next_acceptance_record_id(tuple(records_by_id.values())),
                text=item.text,
                checked=item.checked,
                kind=_acceptance_kind(item.text, issue_status=issue_status),
                origin="model_update",
            )
            records_by_id[matched_record.id] = matched_record
        matched_ids.add(matched_record.id)
        preserve_persisted_state = source_key in unchanged_source_keys
        preserve_persisted_checked = preserve_persisted_state
        if (
            preserve_persisted_checked
            and previous_text_counts.get(item.text, 0)
            == current_text_counts.get(item.text, 0)
            and max(
                previous_text_counts.get(item.text, 0),
                current_text_counts.get(item.text, 0),
            )
            > 1
            and matched_record.checked != item.checked
        ):
            preserve_persisted_checked = False
        preserved_state = matched_record.state if preserve_persisted_state else "active"
        if (
            preserve_persisted_state
            and matched_record.origin != "model_update"
            and matched_record.state == "dropped"
        ):
            source_records = source_records_by_text.get(item.text, [])
            text_count_shrinks = previous_text_counts.get(item.text, 0) > (
                current_text_counts.get(item.text, 0)
            )
            only_dropped_duplicates_remain = (
                previous_text_counts.get(item.text, 0)
                == current_text_counts.get(item.text, 0)
                and current_text_counts.get(item.text, 0) > 1
                and bool(source_records)
                and all(record.state == "dropped" for record in source_records)
            )
            if text_count_shrinks or only_dropped_duplicates_remain:
                preserved_state = "active"
        reconciled.append(
            AcceptanceCriterionRecord(
                id=matched_record.id,
                text=item.text,
                checked=(
                    matched_record.checked
                    if preserve_persisted_checked
                    else item.checked
                ),
                kind=_acceptance_kind(item.text, issue_status=issue_status),
                origin=matched_record.origin,
                state=preserved_state,
            )
        )

    removed_source_counts = {
        text: previous_count - current_counts.get(text, 0)
        for text, previous_count in previous_text_counts.items()
        if previous_count > current_counts.get(text, 0)
    }
    removed_record_ids: set[str] = set()
    unmatched_records_by_text: dict[str, list[AcceptanceCriterionRecord]] = {}
    for record in existing_records:
        if record.id in matched_ids:
            continue
        unmatched_records_by_text.setdefault(record.text, []).append(record)

    for text, removed_source_count in removed_source_counts.items():
        if removed_source_count <= 0:
            continue
        unmatched_records = unmatched_records_by_text.get(text, [])
        for record in unmatched_records:
            if removed_source_count <= 0:
                break
            if record.origin == "model_update":
                continue
            removed_record_ids.add(record.id)
            removed_source_count -= 1
        for record in unmatched_records:
            if removed_source_count <= 0:
                break
            if record.id in removed_record_ids:
                continue
            removed_record_ids.add(record.id)
            removed_source_count -= 1

    for record in existing_records:
        if record.id in matched_ids:
            continue
        if record.id in removed_record_ids:
            continue
        if record.state == "dropped" or record.origin == "model_update":
            reconciled.append(
                AcceptanceCriterionRecord(
                    id=record.id,
                    text=record.text,
                    checked=record.checked,
                    kind=_acceptance_kind(record.text, issue_status=issue_status),
                    origin=record.origin,
                    state=record.state,
                )
            )
            continue
        reconciled.append(
            AcceptanceCriterionRecord(
                id=record.id,
                text=record.text,
                checked=record.checked,
                kind=record.kind,
                origin=record.origin,
                state="dropped",
            )
        )

    return tuple(reconciled)


@dataclass(frozen=True)
class IssueTask:
    issue_ref: IssueRef
    heading: str
    title: str
    body_text: str
    status: str | None
    priority: str | None
    labels: tuple[str, ...]
    source_order: int
    issue_text: str
    acceptance_summary: AcceptanceCriteriaSummary
    source_url: str | None = None


@dataclass(frozen=True)
class PlannedIssueEntry:
    issue_file: Path
    heading: str
    display_title: str
    source_order: int
    status: str | None
    acceptance_criteria: AcceptanceCriteriaSummary
    task: IssueTask | None = None
    ref: "LocalMarkdownIssueRef | None" = None
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None


@dataclass(frozen=True)
class LocalMarkdownIssueRef:
    issue_file: Path
    heading: str
    title: str


@dataclass(frozen=True)
class IssueSection:
    title: str
    body: str
    status: str | None
    priority: str | None
    acceptance_lines: tuple[str, ...]
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...]
    acceptance_total_count: int
    acceptance_completed_count: int
    acceptance_open_count: int
    acceptance_open_review_count: int
    has_open_acceptance: bool
    has_open_review_acceptance: bool

    @property
    def text(self) -> str:
        return self.title + "\n" + self.body

    @property
    def display_title(self) -> str:
        return self.title.split(": ", 1)[1] if ": " in self.title else self.title

    @property
    def acceptance_summary(self) -> AcceptanceCriteriaSummary:
        return AcceptanceCriteriaSummary(
            total_count=self.acceptance_total_count,
            completed_count=self.acceptance_completed_count,
            open_count=self.acceptance_open_count,
            open_review_note_count=self.acceptance_open_review_count,
            items=self.acceptance_criteria_items,
        )


def is_issue_heading(line: str) -> bool:
    return line.startswith(("# Issue ", "## Issue ")) and ":" in line


def issue_heading_native_id(issue_heading: str) -> str:
    match = ISSUE_HEADING_PATTERN.match(issue_heading)
    if match is not None:
        return match.group("native_id").strip()
    return issue_heading.strip()


def local_issue_ref(issue_file: Path, issue_heading: str) -> IssueRef:
    native_issue_id = issue_heading_native_id(issue_heading)
    return IssueRef.for_local_markdown(
        issue_file,
        native_issue_id=native_issue_id,
        display_ref=f"Issue {native_issue_id}",
    )


def issue_heading_title(issue_heading: str) -> str:
    return issue_heading.split(": ", 1)[1] if ": " in issue_heading else issue_heading


def local_issue_work_context(
    issue_file: Path, section: IssueSection
) -> IssueWorkContext:
    issue_ref = local_issue_ref(issue_file, section.title)
    provider_ref = local_issue_provider_ref(issue_file, section.title)
    return IssueWorkContext(
        provider_type="local",
        source_display_ref=str(issue_file),
        editable_workfile=issue_file,
        source_issue_file=issue_file,
        workfile_path=issue_file,
        provider_ref=provider_ref.stable_key,
        source_display_label=str(issue_file),
        selected_issue_text=section.text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=section.text,
        mode="local",
    )


def local_issue_task(
    issue_file: Path, section: IssueSection, *, source_order: int
) -> IssueTask:
    issue_ref = local_issue_ref(issue_file, section.title)
    return IssueTask(
        issue_ref=issue_ref,
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=(),
        source_order=source_order,
        issue_text=section.text,
        acceptance_summary=section.acceptance_summary,
    )


def read_issue_lines(issues_file: Path) -> list[str]:
    return issues_file.read_text(encoding="utf-8").splitlines(keepends=True)


def build_local_issue_work_context(
    issue_file: Path, issue_text: str
) -> IssueWorkContext:
    return local_issue_work_context(issue_file, parse_issue_text(issue_text))


def _materialized_workfile_name(provider_ref: str) -> str:
    safe_ref = re.sub(r"[^A-Za-z0-9._-]+", "-", provider_ref).strip("-._")
    safe_ref = safe_ref[:40] or "issue"
    digest = hashlib.sha1(provider_ref.encode("utf-8")).hexdigest()[:12]
    return f"{safe_ref}-{digest}.md"


def materialize_remote_issue_work_context(
    *,
    artifact_dir: Path,
    provider_ref: str,
    source_display_label: str,
    issue_text: str,
) -> IssueWorkContext:
    selected_issue_text, _changed = synthesize_issue_text_acceptance(issue_text)
    workfile_path = (
        artifact_dir
        / ISSUE_WORKFILE_DIRECTORY
        / _materialized_workfile_name(provider_ref)
    )
    workfile_path.parent.mkdir(parents=True, exist_ok=True)
    workfile_path.write_text(selected_issue_text, encoding="utf-8")
    provider_type = provider_ref.split(":", 1)[0] if ":" in provider_ref else "remote"
    return IssueWorkContext(
        provider_type=provider_type,
        source_display_ref=source_display_label,
        editable_workfile=workfile_path,
        workfile_path=workfile_path,
        provider_ref=provider_ref,
        source_display_label=source_display_label,
        selected_issue_text=selected_issue_text,
        editable_file=workfile_path,
        execution_issue_text=selected_issue_text,
        mode="remote",
    )


def _acceptance_criterion_item(line: str) -> AcceptanceCriterionItem | None:
    stripped = line.lstrip()
    checked = False
    if stripped.startswith("- [x]") or stripped.startswith("- [X]"):
        checked = True
    elif not stripped.startswith("- [ ]"):
        return None
    return AcceptanceCriterionItem(text=stripped[5:].strip(), checked=checked)


def synthesize_issue_text_acceptance(issue_text: str) -> tuple[str, bool]:
    section = parse_issue_text(issue_text)
    if section.acceptance_total_count > 0:
        return issue_text, False

    lines = issue_text.splitlines(keepends=True)
    if not lines:
        raise ValueError("issue text must not be empty")

    title_line = lines[0]
    body_lines = lines[1:]
    acceptance_heading_index: int | None = None
    for index, line in enumerate(body_lines):
        if line.startswith("- **Acceptance criteria**:"):
            acceptance_heading_index = index
            break

    if acceptance_heading_index is not None:
        updated_body_lines = list(body_lines)
        updated_body_lines.insert(
            acceptance_heading_index + 1, SYNTHETIC_ACCEPTANCE_LINE
        )
        return "".join([title_line, *updated_body_lines]), True

    body_text = "".join(body_lines)
    separator = ""
    if body_text and not body_text.endswith("\n"):
        body_text += "\n"
    if body_text and not body_text.endswith("\n\n"):
        separator = "\n"
    return (
        title_line
        + body_text
        + separator
        + "- **Acceptance criteria**:\n"
        + SYNTHETIC_ACCEPTANCE_LINE,
        True,
    )


def synthesize_issue_document_acceptance(document_text: str) -> tuple[str, bool]:
    lines = document_text.splitlines(keepends=True)
    rebuilt: list[str] = []
    current_section_lines: list[str] = []
    changed = False

    for line in lines:
        if is_issue_heading(line):
            if current_section_lines:
                updated_section_text, section_changed = (
                    synthesize_issue_text_acceptance("".join(current_section_lines))
                )
                rebuilt.append(updated_section_text)
                changed = changed or section_changed
            current_section_lines = [line]
            continue
        if current_section_lines:
            current_section_lines.append(line)
            continue
        rebuilt.append(line)

    if current_section_lines:
        updated_section_text, section_changed = synthesize_issue_text_acceptance(
            "".join(current_section_lines)
        )
        rebuilt.append(updated_section_text)
        changed = changed or section_changed

    return "".join(rebuilt), changed


def ensure_local_issue_file_acceptance(issues_file: Path) -> bool:
    original_text = issues_file.read_text(encoding="utf-8")
    updated_text, changed = synthesize_issue_document_acceptance(original_text)
    if changed:
        issues_file.write_text(updated_text, encoding="utf-8")
    return changed


def _build_issue_section(title: str, body_lines: list[str]) -> IssueSection:
    status: str | None = None
    priority: str | None = None
    in_acceptance = False
    acceptance_lines: list[str] = []
    acceptance_criteria_items: list[AcceptanceCriterionItem] = []
    acceptance_total_count = 0
    acceptance_completed_count = 0
    acceptance_open_count = 0
    acceptance_open_review_count = 0
    has_open_acceptance = False
    has_open_review_acceptance = False

    for line in body_lines:
        if line.startswith("- **Status**:"):
            status = line.split(":", 1)[1].strip()
        if line.startswith("- **Priority**:"):
            priority = line.split(":", 1)[1].strip()

        if line.startswith("- **Acceptance criteria**:"):
            in_acceptance = True
            continue

        if line.startswith("- **") and not line.startswith(
            "- **Acceptance criteria**:"
        ):
            in_acceptance = False

        if not in_acceptance:
            continue

        acceptance_lines.append(line)
        criterion = _acceptance_criterion_item(line)
        if criterion is None:
            continue
        acceptance_criteria_items.append(criterion)
        acceptance_total_count += 1
        if criterion.checked:
            acceptance_completed_count += 1
            continue

        acceptance_open_count += 1
        has_open_acceptance = True
        if "[Review note]" in line:
            acceptance_open_review_count += 1
            has_open_review_acceptance = True

    return IssueSection(
        title=title,
        body="".join(body_lines),
        status=status,
        priority=priority,
        acceptance_lines=tuple(acceptance_lines),
        acceptance_criteria_items=tuple(acceptance_criteria_items),
        acceptance_total_count=acceptance_total_count,
        acceptance_completed_count=acceptance_completed_count,
        acceptance_open_count=acceptance_open_count,
        acceptance_open_review_count=acceptance_open_review_count,
        has_open_acceptance=has_open_acceptance,
        has_open_review_acceptance=has_open_review_acceptance,
    )


def is_terminal_issue_status(status: str) -> bool:
    normalized = status.strip().lower()
    return any(
        normalized == terminal_status or normalized.startswith(f"{terminal_status} ")
        for terminal_status in TERMINAL_ISSUE_STATUSES
    )


def parse_issue_sections_text(issue_text: str) -> list[IssueSection]:
    lines = issue_text.splitlines(keepends=True)
    sections: list[IssueSection] = []

    current_title: str | None = None
    current_lines: list[str] = []

    for line in lines:
        if is_issue_heading(line):
            if current_title is not None:
                sections.append(_build_issue_section(current_title, current_lines))
            current_title = line.rstrip("\n")
            current_lines = []
            continue

        if current_title is not None:
            current_lines.append(line)

    if current_title is not None:
        sections.append(_build_issue_section(current_title, current_lines))

    return sections


def parse_issue_sections(issues_file: Path) -> list[IssueSection]:
    return parse_issue_sections_text(issues_file.read_text(encoding="utf-8"))


def parse_issue_text(issue_text: str) -> IssueSection:
    lines = issue_text.splitlines(keepends=True)
    if not lines:
        raise ValueError("issue text must not be empty")
    title = lines[0].rstrip("\n")
    return _build_issue_section(title, lines[1:])


def is_actionable_issue_section(section: IssueSection) -> bool:
    is_terminal = section.status is not None and is_terminal_issue_status(
        section.status
    )
    return section.has_open_acceptance and (
        not is_terminal or section.has_open_review_acceptance
    )


def issue_priority_matches(section: IssueSection, priority: str) -> bool:
    return section.priority is not None and section.priority.strip().lower() == priority


def extract_next_issue(issues_file: Path, *, priority: str | None = None) -> str | None:
    ensure_local_issue_file_acceptance(issues_file)
    for section in parse_issue_sections(issues_file):
        if priority is not None and not issue_priority_matches(section, priority):
            continue
        if is_actionable_issue_section(section):
            return section.text
    return None


def extract_issue_by_title(issues_file: Path, issue_title: str) -> str | None:
    for section in parse_issue_sections(issues_file):
        if section.title == issue_title:
            return section.text
    return None


def find_issue_section_by_display_title(
    issues_file: Path, issue_title: str
) -> IssueSection | None:
    for section in parse_issue_sections(issues_file):
        if section.display_title == issue_title:
            return section
    return None


def find_unique_issue_section_by_display_title(
    issues_file: Path, issue_title: str
) -> IssueSection | None:
    matched_section: IssueSection | None = None
    for section in parse_issue_sections(issues_file):
        if section.display_title != issue_title:
            continue
        if matched_section is not None:
            return None
        matched_section = section
    return matched_section


def find_issue_section_by_heading(
    issues_file: Path, issue_heading: str
) -> IssueSection | None:
    for section in parse_issue_sections(issues_file):
        if section.title == issue_heading:
            return section
    return None


def find_issue_section_by_heading_in_text(
    issue_text: str, issue_heading: str
) -> IssueSection | None:
    for section in parse_issue_sections_text(issue_text):
        if section.title == issue_heading:
            return section
    return None


def issue_files(config: IssueSourceConfig) -> list[Path]:
    return list(local_markdown_issue_provider(config).issue_files())


def issue_source_description(config: IssueSourceConfig) -> str:
    if (
        config.github is not None
        or config.forgejo is not None
        or config.jira is not None
    ):
        return config.description()
    return local_markdown_issue_provider(config).description()


def planned_issue_snapshot(
    config: IssueSourceConfig,
    *,
    limit: int | None = None,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    if config.github is not None:
        return _planned_github_issue_entries(
            config,
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return _planned_forgejo_issue_entries(
            config,
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return _planned_jira_issue_entries(
            config,
            limit=limit,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    return local_markdown_issue_provider(config).planned_issue_snapshot(
        limit=limit,
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue(config: IssueSourceConfig) -> IssueSelection | None:
    if config.github is not None:
        return _next_github_issue_selection(config)
    if config.forgejo is not None:
        return _next_forgejo_issue_selection(config)
    if config.jira is not None:
        return _next_jira_issue_selection(config)
    return local_markdown_issue_provider(config).find_next_issue()


def find_next_issue_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    if config.github is not None:
        return _next_github_issue_selection_with_lock(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return _next_forgejo_issue_selection_with_lock(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return _next_jira_issue_selection_with_lock(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    return local_markdown_issue_provider(config).find_next_issue_with_lock(
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


def find_next_issue_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> IssueSelection | None:
    if config.github is not None:
        return _next_github_issue_selection_for_planning(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.forgejo is not None:
        return _next_forgejo_issue_selection_for_planning(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    if config.jira is not None:
        return _next_jira_issue_selection_for_planning(
            config,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
    return local_markdown_issue_provider(config).find_next_issue_for_planning(
        lock_manager=lock_manager,
        owner=owner,
        include_issue=include_issue,
    )


@dataclass(frozen=True)
class _IssueLockSearchResult:
    selection: IssueSelection | None
    conflicts: tuple[IssueLockConflict, ...]


@dataclass(frozen=True)
class _IssueSectionEntry:
    issue_file: Path
    source_order: int
    section: IssueSection
    ref: LocalMarkdownIssueRef


class LocalMarkdownIssueProvider:
    def __init__(self, config: IssueSourceConfig) -> None:
        self._config = config

    def issue_files(self) -> tuple[Path, ...]:
        return tuple(self._config.issue_files())

    def description(self) -> str:
        return self._config.description()

    def planned_issue_snapshot(
        self,
        *,
        limit: int | None = None,
        lock_manager: IssueLockManager | None = None,
        owner: IssueLockOwner | None = None,
        include_issue: IssueSectionFilter | None = None,
    ) -> tuple[PlannedIssueEntry, ...]:
        if limit is not None and limit <= 0:
            return ()
        entries = self._iter_issue_section_entries()
        priority_entries = list(
            _planned_issue_entries(
                entries,
                priority=NEXT_ISSUE_PRIORITY,
                lock_manager=lock_manager,
                owner=owner,
                include_issue=include_issue,
            )
        )
        if limit is not None and len(priority_entries) >= limit:
            return tuple(priority_entries[:limit])

        general_entries = list(
            _planned_issue_entries(
                entries,
                priority=None,
                skip_priority=True,
                lock_manager=lock_manager,
                owner=owner,
                include_issue=include_issue,
            )
        )
        planned = priority_entries + general_entries
        if limit is None:
            return tuple(planned)
        return tuple(planned[:limit])

    def find_next_issue(self) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_selection = _issue_selection(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            config=self._config,
        )
        if priority_selection is not None:
            return priority_selection
        return _issue_selection(
            entries,
            priority=None,
            skip_priority=True,
            config=self._config,
        )

    def find_next_issue_with_lock(
        self,
        *,
        lock_manager: IssueLockManager,
        owner: IssueLockOwner,
        include_issue: IssueSectionFilter | None = None,
    ) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_result = _locked_issue_conflicts(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
        if priority_result.selection is not None:
            return priority_result.selection

        general_result = _locked_issue_conflicts(
            entries,
            priority=None,
            lock_manager=lock_manager,
            owner=owner,
            skip_priority=True,
            include_issue=include_issue,
        )
        if general_result.selection is not None:
            return general_result.selection

        conflicts = priority_result.conflicts + general_result.conflicts
        if conflicts:
            raise ActionableIssueLocksError(conflicts)
        return None

    def find_next_issue_for_planning(
        self,
        *,
        lock_manager: IssueLockManager,
        owner: IssueLockOwner | None = None,
        include_issue: IssueSectionFilter | None = None,
    ) -> IssueSelection | None:
        entries = self._iter_issue_section_entries()
        priority_result = _planned_issue_conflicts(
            entries,
            priority=NEXT_ISSUE_PRIORITY,
            lock_manager=lock_manager,
            owner=owner,
            include_issue=include_issue,
        )
        if priority_result.selection is not None:
            return priority_result.selection

        general_result = _planned_issue_conflicts(
            entries,
            priority=None,
            lock_manager=lock_manager,
            owner=owner,
            skip_priority=True,
            include_issue=include_issue,
        )
        if general_result.selection is not None:
            return general_result.selection

        conflicts = priority_result.conflicts + general_result.conflicts
        if conflicts:
            raise ActionableIssueLocksError(conflicts)
        return None

    def _iter_issue_section_entries(self) -> tuple[_IssueSectionEntry, ...]:
        entries: list[_IssueSectionEntry] = []
        source_order = 1
        for issues_file in self.issue_files():
            ensure_local_issue_file_acceptance(issues_file)
            for section in parse_issue_sections(issues_file):
                entries.append(
                    _IssueSectionEntry(
                        issue_file=issues_file,
                        source_order=source_order,
                        section=section,
                        ref=LocalMarkdownIssueRef(
                            issue_file=issues_file.resolve(),
                            heading=section.title,
                            title=section.display_title,
                        ),
                    )
                )
                source_order += 1
        return tuple(entries)


def local_markdown_issue_provider(
    config: IssueSourceConfig,
) -> LocalMarkdownIssueProvider:
    return LocalMarkdownIssueProvider(config)


def _planned_issue_entries(
    entries: tuple[_IssueSectionEntry, ...],
    *,
    priority: str | None,
    skip_priority: bool = False,
    lock_manager: IssueLockManager | None = None,
    owner: IssueLockOwner | None = None,
    include_issue: IssueSectionFilter | None = None,
) -> tuple[PlannedIssueEntry, ...]:
    planned: list[PlannedIssueEntry] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        if not _issue_entry_available_for_snapshot(
            entry,
            lock_manager=lock_manager,
            owner=owner,
        ):
            continue
        task = local_issue_task(
            entry.issue_file,
            entry.section,
            source_order=entry.source_order,
        )
        planned.append(
            PlannedIssueEntry(
                issue_file=entry.issue_file,
                heading=entry.section.title,
                display_title=entry.section.display_title,
                source_order=entry.source_order,
                status=entry.section.status,
                acceptance_criteria=entry.section.acceptance_summary,
                task=task,
                ref=entry.ref,
            )
        )
    return tuple(planned)


def _issue_selection(
    entries: tuple[_IssueSectionEntry, ...],
    *,
    priority: str | None,
    skip_priority: bool = False,
    config: IssueSourceConfig,
) -> IssueSelection | None:
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        task = local_issue_task(
            entry.issue_file,
            entry.section,
            source_order=entry.source_order,
        )
        return IssueSelection(
            issue_file=entry.issue_file,
            text=entry.section.text,
            task=task,
            work_context=local_issue_work_context(entry.issue_file, entry.section),
            ref=entry.ref,
            issue_ref=local_issue_provider_ref(entry.issue_file, entry.section.title),
            lifecycle=_local_issue_lifecycle(
                config,
                entry.issue_file,
                entry.section.title,
            ),
        )
    return None


def _local_issue_lifecycle(
    config: IssueSourceConfig, issue_file: Path, issue_heading: str
) -> IssueLifecycle:
    if not config.publish_result_enabled:
        return IssueLifecycle()
    return IssueLifecycle(
        publish_result=lambda publication: publish_local_issue_result(
            issue_file,
            issue_heading=issue_heading,
            publication=publication,
        )
    )


def _github_issue_lifecycle(
    config: IssueSourceConfig, issue_ref: IssueProviderRef
) -> IssueLifecycle:
    def claim() -> IssueClaimResult:
        from jeeves_core.providers.github import (
            GitHubIssueProvider,
            IssueUnavailableError,
        )

        try:
            GitHubIssueProvider(config).claim(issue_ref)
        except IssueUnavailableError as error:
            return IssueClaimResult(status="unavailable", reason=error.message)
        return IssueClaimResult(status="claimed")

    def complete() -> None:
        from jeeves_core.providers.github import GitHubIssueProvider

        GitHubIssueProvider(config).complete(issue_ref)

    def publish_result(publication: CompletionPublication) -> None:
        if not config.publish_result_enabled:
            return
        from jeeves_core.providers.github import GitHubIssueProvider

        GitHubIssueProvider(config).publish_result(issue_ref, publication)

    return IssueLifecycle(
        claim=claim,
        complete=complete,
        publish_result=publish_result,
    )


def _github_issue_task(
    *,
    issue_ref: IssueProviderRef,
    section: IssueSection,
    labels: tuple[str, ...],
    source_order: int,
    issue_text: str,
    source_url: str,
) -> IssueTask:
    return IssueTask(
        issue_ref=IssueRef.create(
            provider_name=issue_ref.provider_name,
            provider_source=issue_ref.provider_source,
            native_issue_id=issue_ref.native_issue_id,
            display_ref=issue_ref.display_ref,
        ),
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=labels,
        source_order=source_order,
        issue_text=issue_text,
        acceptance_summary=section.acceptance_summary,
        source_url=source_url,
    )


def _github_issue_selection(
    issue: object,
    config: IssueSourceConfig,
    *,
    provider: object | None = None,
    source_order: int = 1,
) -> IssueSelection:
    from jeeves_core.providers.github import GitHubIssue, GitHubIssueProvider

    github_provider = provider if provider is not None else GitHubIssueProvider(config)
    github_issue = issue
    if not isinstance(github_issue, GitHubIssue):
        raise TypeError("expected GitHubIssue")
    if not isinstance(github_provider, GitHubIssueProvider):
        raise TypeError("expected GitHubIssueProvider")
    issue_file = github_provider.issue_file(github_issue)
    text = github_provider.materialized_issue_text(github_issue)
    section = parse_issue_text(text)
    issue_ref = github_issue.issue_ref
    work_context = IssueWorkContext(
        provider_type="github",
        source_display_ref=github_issue.display_ref,
        editable_workfile=issue_file,
        source_issue_file=None,
        workfile_path=issue_file,
        provider_ref=issue_ref.stable_key,
        source_display_label=f"GitHub {github_issue.display_ref}",
        selected_issue_text=text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=text,
        mode="remote",
    )
    source_label = f"GitHub {github_issue.display_ref}"
    return IssueSelection(
        issue_file=issue_file,
        text=text,
        task=_github_issue_task(
            issue_ref=issue_ref,
            section=section,
            labels=github_issue.labels,
            source_order=source_order,
            issue_text=text,
            source_url=github_issue.url,
        ),
        work_context=work_context,
        issue_ref=issue_ref,
        source_url=github_issue.url,
        lifecycle=_github_issue_lifecycle(config, issue_ref),
        provider_name=issue_ref.provider_name,
        provider_issue_id=issue_ref.stable_key,
        provider_issue_ref=issue_ref.display_ref,
        source_label=source_label,
        workfile_path=issue_file,
    )


def _iter_github_issue_selections(
    config: IssueSourceConfig,
) -> tuple[IssueSelection, ...]:
    from jeeves_core.providers.github import GitHubIssueProvider

    provider = GitHubIssueProvider(config)
    return tuple(
        _github_issue_selection(
            issue,
            config,
            provider=provider,
            source_order=source_order,
        )
        for source_order, issue in enumerate(provider.list_open_issues(), start=1)
    )


def _planned_github_issue_entries(
    config: IssueSourceConfig,
    *,
    limit: int | None,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> tuple[PlannedIssueEntry, ...]:
    if limit is not None and limit <= 0:
        return ()
    planned: list[PlannedIssueEntry] = []
    for source_order, selection in enumerate(
        _iter_github_issue_selections(config), start=1
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        if lock_manager is not None:
            assert selection.issue_ref is not None
            conflict = _inspect_issue_conflict(
                lock_manager,
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
            )
            if conflict is not None:
                continue
        planned.append(
            PlannedIssueEntry(
                issue_file=selection.issue_file,
                heading=section.title,
                display_title=section.display_title,
                source_order=source_order,
                status=section.status,
                acceptance_criteria=section.acceptance_summary,
                task=selection.task,
                provider_name=selection.provider_name,
                provider_issue_id=selection.provider_issue_id,
                provider_issue_ref=selection.provider_issue_ref,
                source_label=selection.source_label,
                workfile_path=selection.workfile_path,
            )
        )
        if limit is not None and len(planned) >= limit:
            break
    return tuple(planned)


def _next_github_issue_selection(config: IssueSourceConfig) -> IssueSelection | None:
    selections = _iter_github_issue_selections(config)
    return selections[0] if selections else None


def _next_github_issue_selection_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_github_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        try:
            assert selection.issue_ref is not None
            lease = lock_manager.acquire(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
                source_url=selection.source_url,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueSelection(
            issue_file=selection.issue_file,
            text=selection.text,
            task=selection.task,
            work_context=selection.work_context,
            lock=lease,
            issue_ref=selection.issue_ref,
            source_url=selection.source_url,
            lifecycle=selection.lifecycle,
            provider_name=selection.provider_name,
            provider_issue_id=selection.provider_issue_id,
            provider_issue_ref=selection.provider_issue_ref,
            source_label=selection.source_label,
            workfile_path=selection.workfile_path,
        )
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _next_github_issue_selection_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_github_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        assert selection.issue_ref is not None
        conflict = _inspect_issue_conflict(
            lock_manager,
            issue_file=selection.issue_file,
            issue_title=section.display_title,
            owner=owner,
            issue_ref=selection.issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return selection
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _jira_issue_lifecycle(
    config: IssueSourceConfig, issue_ref: IssueProviderRef
) -> IssueLifecycle:
    def claim() -> IssueClaimResult:
        from jeeves_core.providers.jira import IssueUnavailableError, JiraIssueProvider

        try:
            JiraIssueProvider(config).claim(issue_ref)
        except IssueUnavailableError as error:
            return IssueClaimResult(status="unavailable", reason=error.message)
        return IssueClaimResult(status="claimed")

    def complete() -> None:
        from jeeves_core.providers.jira import JiraIssueProvider

        JiraIssueProvider(config).complete(issue_ref)

    def publish_result(publication: CompletionPublication) -> None:
        if not config.publish_result_enabled:
            return
        from jeeves_core.providers.jira import JiraIssueProvider

        JiraIssueProvider(config).publish_result(issue_ref, publication)

    return IssueLifecycle(
        claim=claim,
        complete=complete,
        publish_result=publish_result,
    )


def _forgejo_issue_lifecycle(
    config: IssueSourceConfig, issue_ref: IssueProviderRef
) -> IssueLifecycle:
    def claim() -> IssueClaimResult:
        from jeeves_core.providers.forgejo import (
            ForgejoIssueProvider,
            IssueUnavailableError,
        )

        try:
            ForgejoIssueProvider(config).claim(issue_ref)
        except IssueUnavailableError as error:
            return IssueClaimResult(status="unavailable", reason=error.message)
        return IssueClaimResult(status="claimed")

    def complete() -> None:
        from jeeves_core.providers.forgejo import ForgejoIssueProvider

        ForgejoIssueProvider(config).complete(issue_ref)

    def publish_result(publication: CompletionPublication) -> None:
        if not config.publish_result_enabled:
            return
        from jeeves_core.providers.forgejo import ForgejoIssueProvider

        ForgejoIssueProvider(config).publish_result(issue_ref, publication)

    return IssueLifecycle(
        claim=claim,
        complete=complete,
        publish_result=publish_result,
    )


def _forgejo_issue_task(
    *,
    issue_ref: IssueProviderRef,
    section: IssueSection,
    labels: tuple[str, ...],
    source_order: int,
    issue_text: str,
    source_url: str,
) -> IssueTask:
    return IssueTask(
        issue_ref=IssueRef.create(
            provider_name=issue_ref.provider_name,
            provider_source=issue_ref.provider_source,
            native_issue_id=issue_ref.native_issue_id,
            display_ref=issue_ref.display_ref,
        ),
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=labels,
        source_order=source_order,
        issue_text=issue_text,
        acceptance_summary=section.acceptance_summary,
        source_url=source_url,
    )


def _forgejo_issue_selection(
    issue: object,
    config: IssueSourceConfig,
    *,
    provider: object | None = None,
    source_order: int = 1,
) -> IssueSelection:
    from jeeves_core.providers.forgejo import ForgejoIssue, ForgejoIssueProvider

    forgejo_provider = (
        provider if provider is not None else ForgejoIssueProvider(config)
    )
    forgejo_issue = issue
    if not isinstance(forgejo_issue, ForgejoIssue):
        raise TypeError("expected ForgejoIssue")
    if not isinstance(forgejo_provider, ForgejoIssueProvider):
        raise TypeError("expected ForgejoIssueProvider")
    issue_file = forgejo_provider.issue_file(forgejo_issue)
    text = forgejo_provider.materialized_issue_text(forgejo_issue)
    section = parse_issue_text(text)
    issue_ref = forgejo_issue.issue_ref
    work_context = IssueWorkContext(
        provider_type="forgejo",
        source_display_ref=forgejo_issue.display_ref,
        editable_workfile=issue_file,
        source_issue_file=None,
        workfile_path=issue_file,
        provider_ref=issue_ref.stable_key,
        source_display_label=f"Forgejo {forgejo_issue.display_ref}",
        selected_issue_text=text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=text,
        mode="remote",
    )
    source_label = f"Forgejo {forgejo_issue.display_ref}"
    return IssueSelection(
        issue_file=issue_file,
        text=text,
        task=_forgejo_issue_task(
            issue_ref=issue_ref,
            section=section,
            labels=forgejo_issue.labels,
            source_order=source_order,
            issue_text=text,
            source_url=forgejo_issue.url,
        ),
        work_context=work_context,
        issue_ref=issue_ref,
        source_url=forgejo_issue.url,
        lifecycle=_forgejo_issue_lifecycle(config, issue_ref),
        provider_name=issue_ref.provider_name,
        provider_issue_id=issue_ref.stable_key,
        provider_issue_ref=issue_ref.display_ref,
        source_label=source_label,
        workfile_path=issue_file,
    )


def _iter_forgejo_issue_selections(
    config: IssueSourceConfig,
) -> tuple[IssueSelection, ...]:
    from jeeves_core.providers.forgejo import ForgejoIssueProvider

    provider = ForgejoIssueProvider(config)
    return tuple(
        _forgejo_issue_selection(
            issue,
            config,
            provider=provider,
            source_order=source_order,
        )
        for source_order, issue in enumerate(provider.list_open_issues(), start=1)
    )


def _planned_forgejo_issue_entries(
    config: IssueSourceConfig,
    *,
    limit: int | None,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> tuple[PlannedIssueEntry, ...]:
    if limit is not None and limit <= 0:
        return ()
    planned: list[PlannedIssueEntry] = []
    for source_order, selection in enumerate(
        _iter_forgejo_issue_selections(config), start=1
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        if lock_manager is not None:
            assert selection.issue_ref is not None
            conflict = _inspect_issue_conflict(
                lock_manager,
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
            )
            if conflict is not None:
                continue
        planned.append(
            PlannedIssueEntry(
                issue_file=selection.issue_file,
                heading=section.title,
                display_title=section.display_title,
                source_order=source_order,
                status=section.status,
                acceptance_criteria=section.acceptance_summary,
                task=selection.task,
                provider_name=selection.provider_name,
                provider_issue_id=selection.provider_issue_id,
                provider_issue_ref=selection.provider_issue_ref,
                source_label=selection.source_label,
                workfile_path=selection.workfile_path,
            )
        )
        if limit is not None and len(planned) >= limit:
            break
    return tuple(planned)


def _next_forgejo_issue_selection(config: IssueSourceConfig) -> IssueSelection | None:
    selections = _iter_forgejo_issue_selections(config)
    return selections[0] if selections else None


def _next_forgejo_issue_selection_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_forgejo_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        try:
            assert selection.issue_ref is not None
            lease = lock_manager.acquire(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
                source_url=selection.source_url,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueSelection(
            issue_file=selection.issue_file,
            text=selection.text,
            task=selection.task,
            work_context=selection.work_context,
            lock=lease,
            issue_ref=selection.issue_ref,
            source_url=selection.source_url,
            lifecycle=selection.lifecycle,
            provider_name=selection.provider_name,
            provider_issue_id=selection.provider_issue_id,
            provider_issue_ref=selection.provider_issue_ref,
            source_label=selection.source_label,
            workfile_path=selection.workfile_path,
        )
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _next_forgejo_issue_selection_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_forgejo_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        assert selection.issue_ref is not None
        conflict = _inspect_issue_conflict(
            lock_manager,
            issue_file=selection.issue_file,
            issue_title=section.display_title,
            owner=owner,
            issue_ref=selection.issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return selection
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _jira_issue_task(
    *,
    issue_ref: IssueProviderRef,
    section: IssueSection,
    labels: tuple[str, ...],
    source_order: int,
    issue_text: str,
    source_url: str,
) -> IssueTask:
    return IssueTask(
        issue_ref=IssueRef.create(
            provider_name=issue_ref.provider_name,
            provider_source=issue_ref.provider_source,
            native_issue_id=issue_ref.native_issue_id,
            display_ref=issue_ref.display_ref,
        ),
        heading=section.title,
        title=section.display_title,
        body_text=section.body,
        status=section.status,
        priority=section.priority,
        labels=labels,
        source_order=source_order,
        issue_text=issue_text,
        acceptance_summary=section.acceptance_summary,
        source_url=source_url,
    )


def _jira_issue_selection(
    issue: object,
    config: IssueSourceConfig,
    *,
    provider: object | None = None,
    source_order: int = 1,
) -> IssueSelection:
    from jeeves_core.providers.jira import JiraIssue, JiraIssueProvider

    jira_provider = provider if provider is not None else JiraIssueProvider(config)
    jira_issue = issue
    if not isinstance(jira_issue, JiraIssue):
        raise TypeError("expected JiraIssue")
    if not isinstance(jira_provider, JiraIssueProvider):
        raise TypeError("expected JiraIssueProvider")
    issue_file = jira_provider.issue_file(jira_issue)
    text = jira_provider.materialized_issue_text(jira_issue)
    section = parse_issue_text(text)
    issue_ref = jira_issue.issue_ref
    work_context = IssueWorkContext(
        provider_type="jira",
        source_display_ref=jira_issue.display_ref,
        editable_workfile=issue_file,
        source_issue_file=None,
        workfile_path=issue_file,
        provider_ref=issue_ref.stable_key,
        source_display_label=f"JIRA {jira_issue.display_ref}",
        selected_issue_text=text,
        editable_file=issue_file,
        source_ref=issue_ref,
        original_source_ref=issue_ref,
        execution_issue_text=text,
        mode="remote",
    )
    source_label = f"JIRA {jira_issue.display_ref}"
    return IssueSelection(
        issue_file=issue_file,
        text=text,
        task=_jira_issue_task(
            issue_ref=issue_ref,
            section=section,
            labels=jira_issue.labels,
            source_order=source_order,
            issue_text=text,
            source_url=jira_issue.url,
        ),
        work_context=work_context,
        issue_ref=issue_ref,
        source_url=jira_issue.url,
        lifecycle=_jira_issue_lifecycle(config, issue_ref),
        provider_name=issue_ref.provider_name,
        provider_issue_id=issue_ref.stable_key,
        provider_issue_ref=issue_ref.display_ref,
        source_label=source_label,
        workfile_path=issue_file,
    )


def _iter_jira_issue_selections(
    config: IssueSourceConfig,
) -> tuple[IssueSelection, ...]:
    from jeeves_core.providers.jira import JiraIssueProvider

    provider = JiraIssueProvider(config)
    return tuple(
        _jira_issue_selection(
            issue,
            config,
            provider=provider,
            source_order=source_order,
        )
        for source_order, issue in enumerate(provider.list_open_issues(), start=1)
    )


def _planned_jira_issue_entries(
    config: IssueSourceConfig,
    *,
    limit: int | None,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> tuple[PlannedIssueEntry, ...]:
    if limit is not None and limit <= 0:
        return ()
    planned: list[PlannedIssueEntry] = []
    for source_order, selection in enumerate(
        _iter_jira_issue_selections(config), start=1
    ):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        if lock_manager is not None:
            assert selection.issue_ref is not None
            conflict = _inspect_issue_conflict(
                lock_manager,
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
            )
            if conflict is not None:
                continue
        planned.append(
            PlannedIssueEntry(
                issue_file=selection.issue_file,
                heading=section.title,
                display_title=section.display_title,
                source_order=source_order,
                status=section.status,
                acceptance_criteria=section.acceptance_summary,
                task=selection.task,
                provider_name=selection.provider_name,
                provider_issue_id=selection.provider_issue_id,
                provider_issue_ref=selection.provider_issue_ref,
                source_label=selection.source_label,
                workfile_path=selection.workfile_path,
            )
        )
        if limit is not None and len(planned) >= limit:
            break
    return tuple(planned)


def _next_jira_issue_selection(config: IssueSourceConfig) -> IssueSelection | None:
    selections = _iter_jira_issue_selections(config)
    return selections[0] if selections else None


def _next_jira_issue_selection_with_lock(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_jira_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        try:
            assert selection.issue_ref is not None
            lease = lock_manager.acquire(
                issue_file=selection.issue_file,
                issue_title=section.display_title,
                owner=owner,
                issue_ref=selection.issue_ref,
                source_url=selection.source_url,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        return IssueSelection(
            issue_file=selection.issue_file,
            text=selection.text,
            task=selection.task,
            work_context=selection.work_context,
            lock=lease,
            issue_ref=selection.issue_ref,
            source_url=selection.source_url,
            lifecycle=selection.lifecycle,
            provider_name=selection.provider_name,
            provider_issue_id=selection.provider_issue_id,
            provider_issue_ref=selection.provider_issue_ref,
            source_label=selection.source_label,
            workfile_path=selection.workfile_path,
        )
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _next_jira_issue_selection_for_planning(
    config: IssueSourceConfig,
    *,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    include_issue: IssueSectionFilter | None,
) -> IssueSelection | None:
    conflicts: list[IssueLockConflict] = []
    for selection in _iter_jira_issue_selections(config):
        section = parse_issue_text(selection.text)
        if include_issue is not None and not include_issue(
            selection.issue_file, section
        ):
            continue
        assert selection.issue_ref is not None
        conflict = _inspect_issue_conflict(
            lock_manager,
            issue_file=selection.issue_file,
            issue_title=section.display_title,
            owner=owner,
            issue_ref=selection.issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return selection
    if conflicts:
        raise ActionableIssueLocksError(tuple(conflicts))
    return None


def _issue_entry_available_for_snapshot(
    entry: _IssueSectionEntry,
    *,
    lock_manager: IssueLockManager | None,
    owner: IssueLockOwner | None,
) -> bool:
    if lock_manager is None:
        return True
    issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
    return (
        _inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        is None
    )


def _locked_issue_conflicts(
    entries: tuple[_IssueSectionEntry, ...],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> _IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
        conflict = _inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        try:
            lease = lock_manager.acquire(
                issue_file=entry.issue_file,
                issue_title=entry.ref.title,
                owner=owner,
                issue_ref=issue_ref,
            )
        except IssueLockConflict as error:
            conflicts.append(error)
            continue
        selection_task = local_issue_task(
            entry.issue_file,
            entry.section,
            source_order=entry.source_order,
        )
        return _IssueLockSearchResult(
            selection=IssueSelection(
                issue_file=entry.issue_file,
                text=entry.section.text,
                task=selection_task,
                work_context=local_issue_work_context(entry.issue_file, entry.section),
                lock=lease,
                ref=entry.ref,
                issue_ref=issue_ref,
            ),
            conflicts=tuple(conflicts),
        )
    return _IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))


def _planned_issue_conflicts(
    entries: tuple[_IssueSectionEntry, ...],
    *,
    priority: str | None,
    lock_manager: IssueLockManager,
    owner: IssueLockOwner | None,
    skip_priority: bool = False,
    include_issue: IssueSectionFilter | None = None,
) -> _IssueLockSearchResult:
    conflicts: list[IssueLockConflict] = []
    for entry in entries:
        if skip_priority and issue_priority_matches(entry.section, NEXT_ISSUE_PRIORITY):
            continue
        if priority is not None and not issue_priority_matches(entry.section, priority):
            continue
        if not is_actionable_issue_section(entry.section):
            continue
        if include_issue is not None and not include_issue(
            entry.issue_file, entry.section
        ):
            continue
        issue_ref = local_issue_provider_ref(entry.issue_file, entry.section.title)
        conflict = _inspect_issue_conflict(
            lock_manager,
            issue_file=entry.issue_file,
            issue_title=entry.ref.title,
            owner=owner,
            issue_ref=issue_ref,
        )
        if conflict is not None:
            conflicts.append(conflict)
            continue
        return _IssueLockSearchResult(
            selection=IssueSelection(
                issue_file=entry.issue_file,
                text=entry.section.text,
                task=local_issue_task(
                    entry.issue_file,
                    entry.section,
                    source_order=entry.source_order,
                ),
                work_context=local_issue_work_context(entry.issue_file, entry.section),
                ref=entry.ref,
                issue_ref=issue_ref,
            ),
            conflicts=tuple(conflicts),
        )
    return _IssueLockSearchResult(selection=None, conflicts=tuple(conflicts))


def _inspect_issue_conflict(
    lock_manager: IssueLockManager,
    *,
    issue_file: Path,
    issue_title: str,
    owner: IssueLockOwner | None,
    issue_ref: IssueProviderRef,
) -> IssueLockConflict | None:
    provider_conflict = lock_manager.inspect_conflict(
        issue_file=issue_file,
        issue_title=issue_title,
        owner=owner,
        issue_ref=issue_ref,
    )
    if provider_conflict is not None:
        return provider_conflict
    return lock_manager.inspect_conflict(
        issue_file=issue_file,
        issue_title=issue_title,
        owner=owner,
    )
