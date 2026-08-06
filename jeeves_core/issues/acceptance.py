from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

TERMINAL_ISSUE_STATUSES = {
    "closed",
    "superseded",
    "cancelled",
    "rejected",
    "won't do",
    "wont do",
    "done",
}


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


def is_terminal_issue_status(status: str) -> bool:
    normalized = status.strip().lower()
    return any(
        normalized == terminal_status or normalized.startswith(f"{terminal_status} ")
        for terminal_status in TERMINAL_ISSUE_STATUSES
    )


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
        if record.id in matched_ids or record.id in removed_record_ids:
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
