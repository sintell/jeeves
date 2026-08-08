from __future__ import annotations

from pathlib import Path
from typing import Callable, Literal, cast

from jeeves_core.core.config import Config
from jeeves_core.core.errors import die
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.issues.acceptance import active_acceptance_criteria_items
from jeeves_core.issues.models import (
    CompletionPublication,
    IssueLifecycle,
    IssueLifecycleError,
    IssueSelection,
)
from jeeves_core.issues.parsing import extract_issue_by_title, parse_issue_text
from jeeves_core.issues.results import publish_local_issue_result
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError

PostReviewAction = Literal[
    "advance_cycle",
    "publish_result",
    "complete_issue",
]

FINALIZATION_POST_REVIEW_ACTIONS = frozenset({"publish_result", "complete_issue"})


def complete_issue_after_review(selection: IssueSelection) -> None:
    selection.lifecycle.complete()


def configured_local_issue_lifecycle(
    config: Config, *, issue_file: Path, issue_heading: str
) -> IssueLifecycle:
    if (
        not config.issue_source.is_local
        or not config.issue_source.publish_result_enabled
    ):
        return IssueLifecycle()
    return IssueLifecycle(
        publish_result=lambda publication: publish_local_issue_result(
            issue_file,
            issue_heading=issue_heading,
            publication=publication,
        )
    )


def _parsed_stage_report(
    manifest: RunManifest, issue_index: int, stage_name: str
) -> dict[str, object]:
    issue_entry = manifest.selected_issues[issue_index]
    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise RuntimeError("manifest issue stages missing for completion publication")
    for stage_entry in reversed(stages):
        if stage_entry.get("stage_name") != stage_name:
            continue
        if stage_entry.get("status") != "completed":
            continue
        parsed_report = stage_entry.get("parsed_report")
        if isinstance(parsed_report, dict):
            return cast(dict[str, object], parsed_report)
        break
    raise RuntimeError(f"manifest missing completed {stage_name} report")


def build_completion_publication(
    manifest: RunManifest, issue_index: int
) -> CompletionPublication:
    issue_entry = manifest.selected_issues[issue_index]
    implementation_report = _parsed_stage_report(
        manifest, issue_index, "implementation"
    )
    review_status = issue_entry.get("review_status")
    review_skip_reason = issue_entry.get("review_skip_reason")
    implementation_commit = issue_entry.get("implementation_commit")
    if not isinstance(implementation_commit, str) or not implementation_commit:
        implementation_commit = None
    implementation_work_summary = implementation_report.get("changed_files")
    if (
        not isinstance(implementation_work_summary, str)
        or not implementation_work_summary
    ):
        implementation_work_summary = "none"

    def field_text(report: dict[str, object], field_name: str) -> str:
        value = report.get(field_name)
        return value if isinstance(value, str) and value else "none"

    review_findings = "none"
    review_notes = "none"
    if review_status == "skipped":
        skip_reason = (
            review_skip_reason
            if isinstance(review_skip_reason, str) and review_skip_reason
            else "review skipped after implementation"
        )
        review_findings = f"not run ({skip_reason})"
        review_notes = f"not run ({skip_reason})"
    else:
        review_report = _parsed_stage_report(manifest, issue_index, "review")
        review_findings = field_text(review_report, "findings")
        review_notes = field_text(review_report, "review_notes")

    return CompletionPublication(
        task_key=implementation_commit
        or (
            f"{issue_entry.get('base_commit', 'working-tree')}:"
            f"{implementation_work_summary}"
        ),
        implementation_commit=implementation_commit,
        implementation_work_summary=implementation_work_summary,
        quality_gates=field_text(implementation_report, "quality_gates"),
        assumptions=field_text(implementation_report, "assumptions"),
        follow_up=field_text(implementation_report, "follow_up"),
        review_findings=review_findings,
        review_notes=review_notes,
    )


def publish_issue_after_review(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    lifecycle: IssueLifecycle,
) -> None:
    if not config.issue_source.publish_result_enabled:
        return
    publication = build_completion_publication(manifest, issue_index)
    log.line(
        "Publishing completion result: "
        f"task_key={publication.task_key} issue_title={issue_title!r}"
    )
    lifecycle.publish_result(publication)


def finalize_issue_after_review(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    issue_file: Path,
    stage_issue_text: str,
    lifecycle: IssueLifecycle,
    provider_request_error_message: Callable[[Config, ProviderHttpError], str],
) -> None:
    action = manifest.issue_post_review_action(issue_index)
    if action not in FINALIZATION_POST_REVIEW_ACTIONS:
        action = "publish_result"
        manifest.record_post_review_action(issue_index, action=action)
    try:
        if action == "publish_result":
            publish_issue_after_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=issue_title,
                lifecycle=lifecycle,
            )
            manifest.record_post_review_action(issue_index, action="complete_issue")
        complete_issue_after_review(
            IssueSelection(
                issue_file=issue_file,
                text=stage_issue_text,
                lifecycle=lifecycle,
            )
        )
    except ProviderHttpError as error:
        log.line(
            "Provider result publication failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            provider_request_error_message(config, error),
            classification=error.classification,
            issue_title=issue_title,
            stage="review",
        )
    except IssueLifecycleError as error:
        log.line(
            "Provider finalization failed: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            error.message,
            classification=error.classification,
            issue_title=issue_title,
            stage="review",
        )
    except OSError as error:
        log.line(f"Local result publication failed: {error}")
        die(
            f"failed to publish completion result: {error}",
            classification="issue_publication_failed",
            issue_title=issue_title,
            stage="review",
        )
    manifest.clear_post_review_action(issue_index)


def finalize_issue_after_skipped_review(
    *,
    config: Config,
    log: LogWriter,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    issue_file: Path,
    stage_issue_text: str,
    lifecycle: IssueLifecycle,
    provider_request_error_message: Callable[[Config, ProviderHttpError], str],
) -> None:
    action = manifest.issue_post_review_action(issue_index)
    if action not in FINALIZATION_POST_REVIEW_ACTIONS:
        action = "publish_result"
        manifest.record_post_review_action(issue_index, action=action)
    try:
        if action == "publish_result":
            publish_issue_after_review(
                config=config,
                log=log,
                manifest=manifest,
                issue_index=issue_index,
                issue_title=issue_title,
                lifecycle=lifecycle,
            )
            manifest.record_post_review_action(issue_index, action="complete_issue")
        complete_issue_after_review(
            IssueSelection(
                issue_file=issue_file,
                text=stage_issue_text,
                lifecycle=lifecycle,
            )
        )
    except ProviderHttpError as error:
        log.line(
            "Provider result publication failed after skipped review: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            provider_request_error_message(config, error),
            classification=error.classification,
            issue_title=issue_title,
            stage="implementation",
        )
    except IssueLifecycleError as error:
        log.line(
            "Provider finalization failed after skipped review: "
            f"classification={error.classification} message={error.message!r}"
        )
        die(
            error.message,
            classification=error.classification,
            issue_title=issue_title,
            stage="implementation",
        )
    except OSError as error:
        log.line(f"Local result publication failed after skipped review: {error}")
        die(
            f"failed to publish completion result: {error}",
            classification="issue_publication_failed",
            issue_title=issue_title,
            stage="implementation",
        )
    manifest.clear_post_review_action(issue_index)


def resume_post_review_cycle(
    *,
    manifest: RunManifest,
    issue_index: int,
    issue_title: str,
    target_cycle: int | None,
) -> None:
    if manifest.issue_post_review_action(issue_index) != "advance_cycle":
        return
    current_cycle = manifest.issue_current_cycle(issue_index)
    if target_cycle is None:
        target_cycle = current_cycle + 1
    if current_cycle > target_cycle:
        raise RuntimeError(
            "manifest recorded post-review target cycle behind current cycle "
            f"for issue {issue_title!r}"
        )
    if current_cycle == target_cycle:
        return
    if current_cycle + 1 != target_cycle:
        raise RuntimeError(
            "manifest recorded invalid post-review target cycle "
            f"for issue {issue_title!r}"
        )
    manifest.advance_issue_cycle(issue_index)


def refresh_manifest_issue_acceptance_criteria(
    manifest: RunManifest,
    *,
    issue_index: int,
    issue_work_context: IssueWorkContext,
    issue_heading: str,
) -> None:
    issue_text = extract_issue_by_title(
        issue_work_context.editable_workfile, issue_heading
    )
    if issue_text is None:
        return
    parsed_issue = parse_issue_text(issue_text)
    manifest.record_issue_acceptance_criteria(
        issue_index,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )


def issue_open_acceptance_count(manifest: RunManifest, issue_index: int) -> int:
    return sum(
        1
        for item in active_acceptance_criteria_items(
            manifest.issue_acceptance_records(issue_index)
        )
        if not item.checked
    )


def issue_cycle_exhaustion_message(
    *, issue_title: str, cycle_number: int, max_issue_cycles: int, open_count: int
) -> str:
    return (
        "issue cycle cap reached with unresolved acceptance criteria: "
        f"issue={issue_title!r} cycle={cycle_number}/{max_issue_cycles} "
        f"open_criteria={open_count}"
    )
