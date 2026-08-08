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


def _field_text(report: dict[str, object], field_name: str) -> str:
    value = report.get(field_name)
    return value if isinstance(value, str) and value else "none"


def _group_task_entries(
    manifest: RunManifest, issue_index: int
) -> tuple[dict[str, object], ...]:
    issue_entry = manifest.selected_issues[issue_index]
    group_entry = issue_entry.get("issue_group")
    if not isinstance(group_entry, dict):
        return (issue_entry,)
    atomic_tasks = group_entry.get("atomic_tasks")
    if not isinstance(atomic_tasks, list) or not atomic_tasks:
        return (issue_entry,)
    tasks = tuple(task for task in atomic_tasks if isinstance(task, dict))
    return tasks or (issue_entry,)


def _parsed_stage_report_from_task(
    task_entry: dict[str, object], stage_name: str
) -> dict[str, object] | None:
    stages = task_entry.get("stages")
    if not isinstance(stages, list):
        return None
    for stage_entry in reversed(stages):
        if not isinstance(stage_entry, dict):
            continue
        if stage_entry.get("stage_name") != stage_name:
            continue
        if stage_entry.get("status") != "completed":
            continue
        parsed_report = stage_entry.get("parsed_report")
        if isinstance(parsed_report, dict):
            return cast(dict[str, object], parsed_report)
        return None
    return None


def build_completion_publication(
    manifest: RunManifest, issue_index: int
) -> CompletionPublication:
    issue_entry = manifest.selected_issues[issue_index]
    task_entries = _group_task_entries(manifest, issue_index)
    if len(task_entries) == 1:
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

        single_review_findings = "none"
        single_review_notes = "none"
        if review_status == "skipped":
            skip_reason = (
                review_skip_reason
                if isinstance(review_skip_reason, str) and review_skip_reason
                else "review skipped after implementation"
            )
            single_review_findings = f"not run ({skip_reason})"
            single_review_notes = f"not run ({skip_reason})"
        else:
            review_report = _parsed_stage_report(manifest, issue_index, "review")
            single_review_findings = _field_text(review_report, "findings")
            single_review_notes = _field_text(review_report, "review_notes")

        return CompletionPublication(
            task_key=implementation_commit
            or (
                f"{issue_entry.get('base_commit', 'working-tree')}:"
                f"{implementation_work_summary}"
            ),
            implementation_commit=implementation_commit,
            implementation_work_summary=implementation_work_summary,
            quality_gates=_field_text(implementation_report, "quality_gates"),
            assumptions=_field_text(implementation_report, "assumptions"),
            follow_up=_field_text(implementation_report, "follow_up"),
            review_findings=single_review_findings,
            review_notes=single_review_notes,
        )

    implementation_commits: list[str] = []
    implementation_work: list[str] = []
    quality_gates: list[str] = []
    assumptions: list[str] = []
    follow_up: list[str] = []
    review_findings_parts: list[str] = []
    review_notes_parts: list[str] = []
    for task_entry in task_entries:
        task_title = str(task_entry.get("issue_title") or "atomic task")
        task_implementation_report = _parsed_stage_report_from_task(
            task_entry, "implementation"
        )
        if task_implementation_report is None:
            raise RuntimeError(
                f"manifest missing completed implementation report for {task_title!r}"
            )
        implementation_commit = task_entry.get("implementation_commit")
        if isinstance(implementation_commit, str) and implementation_commit:
            implementation_commits.append(implementation_commit)
        implementation_work.append(
            f"{task_title}: {_field_text(task_implementation_report, 'changed_files')}"
        )
        quality_gates.append(
            f"{task_title}: {_field_text(task_implementation_report, 'quality_gates')}"
        )
        assumptions.append(
            f"{task_title}: {_field_text(task_implementation_report, 'assumptions')}"
        )
        follow_up.append(
            f"{task_title}: {_field_text(task_implementation_report, 'follow_up')}"
        )
        review_status = task_entry.get("review_status")
        review_skip_reason = task_entry.get("review_skip_reason")
        if review_status == "skipped":
            skip_reason = (
                review_skip_reason
                if isinstance(review_skip_reason, str) and review_skip_reason
                else "review skipped after implementation"
            )
            review_findings_parts.append(f"{task_title}: not run ({skip_reason})")
            review_notes_parts.append(f"{task_title}: not run ({skip_reason})")
            continue
        task_review_report = _parsed_stage_report_from_task(task_entry, "review")
        if task_review_report is None:
            raise RuntimeError(
                f"manifest missing completed review report for {task_title!r}"
            )
        review_findings_parts.append(
            f"{task_title}: {_field_text(task_review_report, 'findings')}"
        )
        review_notes_parts.append(
            f"{task_title}: {_field_text(task_review_report, 'review_notes')}"
        )

    return CompletionPublication(
        task_key=str(
            issue_entry.get("issue_id")
            or issue_entry.get("base_commit")
            or "task-group"
        ),
        implementation_commit=", ".join(implementation_commits) or None,
        implementation_work_summary="; ".join(implementation_work) or "none",
        quality_gates="; ".join(quality_gates) or "none",
        assumptions="; ".join(assumptions) or "none",
        follow_up="; ".join(follow_up) or "none",
        review_findings="; ".join(review_findings_parts) or "none",
        review_notes="; ".join(review_notes_parts) or "none",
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
        whole_file_text = issue_work_context.editable_workfile.read_text(
            encoding="utf-8"
        )
        first_line = whole_file_text.splitlines()[0:1]
        if first_line and first_line[0] == issue_heading:
            issue_text = whole_file_text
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
