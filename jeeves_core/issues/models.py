from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.acceptance import (
    AcceptanceCriteriaSummary,
    AcceptanceCriterionItem,
)
from jeeves_core.issues.identity import IssueProviderRef, normalized_issue_file
from jeeves_core.issues.locks import IssueLockConflict, IssueLockLease

NEXT_ISSUE_PRIORITY = "next"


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
        issue_ref = cls.create(
            provider_name=str(provider_name),
            provider_source=str(provider_source),
            native_issue_id=str(native_issue_id),
            display_ref=str(display_ref),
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
    implementation_commit: str | None
    quality_gates: str
    assumptions: str
    follow_up: str
    review_findings: str
    review_notes: str
    implementation_work_summary: str = "none"

    @property
    def marker(self) -> str:
        return f"<!-- jeeves:completion-report task={self.task_key} -->"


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
    ref: LocalMarkdownIssueRef | None = None
    issue_ref: IssueProviderRef | None = None
    source_url: str | None = None
    lifecycle: IssueLifecycle = IssueLifecycle()
    provider_name: str | None = None
    provider_issue_id: str | None = None
    provider_issue_ref: str | None = None
    source_label: str | None = None
    workfile_path: Path | None = None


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
    ref: LocalMarkdownIssueRef | None = None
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
    has_completion_publication: bool = False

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


IssueSectionFilter = Callable[[Path, IssueSection], bool]


@dataclass(frozen=True)
class LocalIssueSectionEntry:
    issue_file: Path
    source_order: int
    section: IssueSection
    ref: LocalMarkdownIssueRef


@dataclass(frozen=True)
class IssueLockSearchResult:
    selection: IssueSelection | None
    conflicts: tuple[IssueLockConflict, ...]
