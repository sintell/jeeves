from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, cast

from jeeves_core.core.config import Config
from jeeves_core.execution.contexts import GitRuntimeContext
from jeeves_core.execution.finalization import (
    FINALIZATION_POST_REVIEW_ACTIONS,
    PostReviewAction,
    configured_local_issue_lifecycle,
    issue_cycle_exhaustion_message,
    issue_open_acceptance_count,
)
from jeeves_core.execution.git_safety import (
    allowed_dirty_issue_paths,
    background_issue_source_paths,
    ensure_changed_files_match,
    ensure_clean_worktree,
    owned_dirty_issue_paths,
)
from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.postconditions import git_branch_exists
from jeeves_core.execution.stages import (
    PipelineStage,
    StageState,
    pipeline_stage_index_by_name,
    pipeline_stages,
)
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    issue_provider_ref_from_mapping,
)
from jeeves_core.issues.models import (
    CompletionPublication,
    IssueClaimResult,
    IssueLifecycle,
    IssueLifecycleError,
)
from jeeves_core.issues.parsing import extract_issue_by_title, parse_issue_sections
from jeeves_core.persistence.run_manifest import (
    PersistedPipelineCursor,
    RunManifest,
)
from jeeves_core.providers.http import ProviderHttpError


@dataclass(frozen=True)
class ResumeValidationError(Exception):
    classification: str
    detail: str

    def message(self) -> str:
        return f"{self.classification}: {self.detail}"


@dataclass(frozen=True)
class ResumePlan:
    issue_index: int
    iteration_number: int
    issue_file: Path
    issue_work_context: IssueWorkContext
    issue_heading: str
    issue_title: str
    issue_text: str
    issue_ref: IssueProviderRef | None
    source_url: str | None
    start_stage_index: int
    resume_state: StageState
    issue_lifecycle: IssueLifecycle
    post_review_action: PostReviewAction | None = None
    post_review_target_cycle: int | None = None


def recorded_manifest_path(manifest: RunManifest, value: object) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return manifest.artifact_dir / path


def observer_issue_paths(
    manifest: RunManifest, issue_index: int, issue_file: Path
) -> tuple[Path | None, Path]:
    issue_entry = manifest.selected_issues[issue_index]
    original_issue_file = recorded_manifest_path(
        manifest, issue_entry.get("original_issue_file")
    )
    execution_issue_file = recorded_manifest_path(
        manifest, issue_entry.get("execution_issue_file")
    )
    return original_issue_file, execution_issue_file or issue_file


def stage_index_by_name(stage_name: str) -> int:
    try:
        return pipeline_stage_index_by_name(stage_name)
    except KeyError as error:
        raise ResumeValidationError(
            "resume_unsupported_stage",
            f"manifest recorded unknown stage {stage_name!r}",
        ) from error


def _issue_uses_planning_pipeline(issue_entry: dict[str, object]) -> bool:
    stages = issue_entry.get("stages")
    if isinstance(stages, list) and any(
        isinstance(stage, dict) and stage.get("stage_name") == "planning"
        for stage in stages
    ):
        return True
    cursor = issue_entry.get("pipeline_cursor")
    if isinstance(cursor, dict) and cursor.get("stage_name") == "planning":
        return True
    group = issue_entry.get("issue_group")
    if not isinstance(group, dict):
        return False
    parent_stages = group.get("parent_stages")
    if isinstance(parent_stages, list) and any(
        isinstance(stage, dict) and stage.get("stage_name") == "planning"
        for stage in parent_stages
    ):
        return True
    parent_cursor = group.get("parent_pipeline_cursor")
    if (
        isinstance(parent_cursor, dict)
        and parent_cursor.get("stage_name") == "planning"
    ):
        return True
    return group.get("planning_decision") is not None


def _pipeline_stages_for_issue(
    issue_entry: dict[str, object],
) -> tuple[PipelineStage, ...]:
    return pipeline_stages(include_planning=_issue_uses_planning_pipeline(issue_entry))


def _stage_index_in(
    stages: tuple[PipelineStage, ...], stage_name: str
) -> int:
    for index, stage in enumerate(stages):
        if stage.name == stage_name:
            return index
    raise ResumeValidationError(
        "resume_unsupported_stage",
        f"manifest recorded unknown stage {stage_name!r}",
    )


def _has_failed_quality_gate_result(
    manifest: RunManifest, issue_index: int, cycle_number: int
) -> bool:
    return any(
        result.get("cycle_number", 1) == cycle_number
        and result.get("status") == "failed"
        for result in manifest.quality_gate_results(issue_index)
    )


def infer_resume_target(
    manifest: RunManifest,
    issue_index: int,
    issue_entry: dict[str, object],
) -> tuple[StageState, int, PostReviewAction | None, int | None]:
    pipeline = _pipeline_stages_for_issue(issue_entry)
    current_state = issue_entry.get("current_state")
    if current_state == "commit_done":
        return "commit_done", _stage_index_in(pipeline, "commit"), None, None
    post_review_action = issue_entry.get("post_review_action")
    post_review_target_cycle = issue_entry.get("post_review_target_cycle")
    if isinstance(post_review_target_cycle, bool):
        post_review_target_cycle = int(post_review_target_cycle)
    elif isinstance(post_review_target_cycle, (int, float, str)):
        post_review_target_cycle = int(post_review_target_cycle)
    else:
        post_review_target_cycle = None
    if current_state == "review_done" and post_review_action == "advance_cycle":
        return (
            "review_done",
            _stage_index_in(pipeline, "implementation"),
            "advance_cycle",
            post_review_target_cycle,
        )
    if current_state == "review_skipped":
        if not isinstance(post_review_action, str) or not post_review_action:
            post_review_action = None
        return (
            "review_skipped",
            _stage_index_in(pipeline, "review"),
            cast(PostReviewAction | None, post_review_action),
            post_review_target_cycle,
        )

    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing stage records",
        )
    cursor = manifest.pipeline_cursor(issue_index)
    if not stages and cursor is None:
        return "selected", 0, None, None
    if cursor is None:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing pipeline cursor metadata",
        )
    _validate_pipeline_cursor(issue_entry, cursor)
    cursor_stage_index = (
        -1
        if cursor.stage_name == "selection"
        else _stage_index_in(pipeline, cursor.stage_name)
    )
    if (
        current_state == "quality_gates_done"
        and cursor.stage_name == "quality_gates"
        and manifest.issue_current_cycle(issue_index) > cursor.cycle_number
        and _has_failed_quality_gate_result(
            manifest, issue_index, cursor.cycle_number
        )
    ):
        return (
            "quality_gates_done",
            _stage_index_in(pipeline, "implementation"),
            None,
            None,
        )

    last_completed_state: StageState = "selected"
    for index, stage in enumerate(pipeline):
        stage_entry = manifest.latest_stage_entry_for_cycle(
            issue_index, stage.name, cursor.cycle_number
        )
        if stage_entry is None:
            if index < cursor_stage_index:
                if _allows_missing_prior_stage_record(
                    manifest=manifest,
                    issue_index=issue_index,
                    stage=stage,
                    cycle_number=cursor.cycle_number,
                ):
                    last_completed_state = stage.completed_state
                    continue
                raise ResumeValidationError(
                    "resume_manifest_invalid",
                    (
                        "manifest pipeline cursor skips earlier stage records "
                        "in same cycle"
                    ),
                )
            return last_completed_state, index, None, None
        _validate_stage_entry_identity(stage, stage_entry, cursor.cycle_number)
        stage_status = stage_entry.get("status")
        if stage_status == "failed":
            raise ResumeValidationError(
                "resume_failed_stage",
                "manifest last recorded stage failed and cannot be resumed safely",
            )
        if stage_status == "completed":
            _validate_completed_stage_result(stage, stage_entry)
            last_completed_state = stage.completed_state
            continue
        if stage_status in {"running", "interrupted"}:
            _validate_resume_cursor_stage(cursor, stage_entry)
            return last_completed_state, index, None, None
        raise ResumeValidationError(
            "resume_manifest_invalid",
            f"manifest recorded unsupported stage status {stage_status!r}",
        )

    if last_completed_state == "commit_done":
        return "review_done", _stage_index_in(pipeline, "commit"), None, None
    return "review_done", _stage_index_in(pipeline, "implementation"), None, None


def _validate_pipeline_cursor(
    issue_entry: dict[str, object], cursor: PersistedPipelineCursor
) -> None:
    issue_id = issue_entry.get("issue_id")
    if not isinstance(issue_id, str) or not issue_id:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing issue identity metadata",
        )
    group_entry = issue_entry.get("issue_group")
    current_atomic_task_id = issue_id
    parent_issue_id = issue_id
    if isinstance(group_entry, dict):
        group_id = group_entry.get("group_id")
        if isinstance(group_id, str) and cursor.group_id != group_id:
            raise ResumeValidationError(
                "resume_manifest_invalid",
                "manifest pipeline cursor identity does not match selected issue",
            )
        group_parent = group_entry.get("parent_issue_id")
        if isinstance(group_parent, str) and group_parent:
            parent_issue_id = group_parent
        group_current = group_entry.get("current_atomic_task_id")
        if isinstance(group_current, str) and group_current:
            current_atomic_task_id = group_current
    parent_planning_cursor = (
        cursor.stage_name == "planning" and cursor.atomic_task_id == parent_issue_id
    )
    if cursor.issue_id != issue_id or (
        cursor.atomic_task_id != current_atomic_task_id and not parent_planning_cursor
    ):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest pipeline cursor identity does not match selected issue",
        )
    if cursor.attempt_number < 0 or cursor.cycle_number < 1:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest pipeline cursor contains invalid cycle or attempt metadata",
        )
    if cursor.stage_name != "selection":
        stage_index_by_name(cursor.stage_name)


def _validate_stage_entry_identity(
    stage: PipelineStage, stage_entry: dict[str, object], cycle_number: int
) -> None:
    stage_name = stage_entry.get("stage_name")
    stage_kind = stage_entry.get("stage_kind")
    recorded_cycle = stage_entry.get("cycle_number")
    attempt_number = stage_entry.get("attempt_number")
    expected_name = stage.name
    expected_kind = stage.runner.kind
    if stage_name != expected_name or stage_kind != expected_kind:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            f"manifest recorded unexpected stage identity for {expected_name!r}",
        )
    if (
        recorded_cycle != cycle_number
        or not isinstance(attempt_number, int)
        or attempt_number < 1
    ):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            f"manifest recorded invalid stage metadata for {expected_name!r}",
        )


def _allows_missing_prior_stage_record(
    *,
    manifest: RunManifest,
    issue_index: int,
    stage: PipelineStage,
    cycle_number: int,
) -> bool:
    if stage.name == "planning":
        return True
    if stage.name != "quality_gates":
        return False
    return (
        manifest.latest_stage_entry_for_cycle(issue_index, "review", cycle_number)
        is not None
    )


def _validate_completed_stage_result(
    stage: PipelineStage, stage_entry: dict[str, object]
) -> None:
    expected_kind = stage.runner.kind
    returncode = stage_entry.get("backend_return_code")
    if returncode != 0:
        raise ResumeValidationError(
                "resume_manifest_invalid",
                f"completed stage {stage.name!r} is missing successful result metadata",
            )
    if expected_kind == "model":
        if stage_entry.get("parsed_report") is None:
            raise ResumeValidationError(
                "resume_manifest_invalid",
                f"completed model stage {stage.name!r} is missing report artifacts",
            )


def _validate_resume_cursor_stage(
    cursor: PersistedPipelineCursor, stage_entry: dict[str, object]
) -> None:
    if (
        stage_entry.get("stage_name") != cursor.stage_name
        or stage_entry.get("status") != cursor.status
        or stage_entry.get("attempt_number") != cursor.attempt_number
        or stage_entry.get("cycle_number") != cursor.cycle_number
    ):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest pipeline cursor does not match last incomplete stage attempt",
        )


def infer_missing_post_review_intent(
    issue_entry: dict[str, object],
    *,
    open_acceptance_count: int,
    max_issue_cycles: int,
) -> tuple[PostReviewAction, int | None] | None:
    if issue_entry.get("current_state") == "review_skipped":
        if open_acceptance_count == 0:
            return "publish_result", None
        return None
    if issue_entry.get("current_state") != "review_done":
        return None
    post_review_action = issue_entry.get("post_review_action")
    if isinstance(post_review_action, str) and post_review_action:
        return None
    stages = issue_entry.get("stages")
    if not isinstance(stages, list) or not stages:
        return None
    last_stage = stages[-1]
    if (
        not isinstance(last_stage, dict)
        or last_stage.get("stage_name") != "review"
        or last_stage.get("status") != "completed"
    ):
        return None
    if open_acceptance_count == 0:
        return "publish_result", None

    current_cycle_value = issue_entry.get("current_issue_cycle", 1)
    current_cycle = (
        int(current_cycle_value)
        if isinstance(current_cycle_value, (int, float, str))
        else 1
    )
    last_review_cycle_value = last_stage.get("cycle_number", current_cycle)
    last_review_cycle = (
        int(last_review_cycle_value)
        if isinstance(last_review_cycle_value, (int, float, str))
        else current_cycle
    )
    target_cycle = (
        current_cycle if current_cycle > last_review_cycle else last_review_cycle + 1
    )
    if target_cycle > max_issue_cycles:
        return None
    return "advance_cycle", target_cycle


def review_done_gap_reached_issue_cycle_cap(
    issue_entry: dict[str, object],
    *,
    open_acceptance_count: int,
    max_issue_cycles: int,
) -> bool:
    if issue_entry.get("current_state") != "review_done" or open_acceptance_count <= 0:
        return False
    post_review_action = issue_entry.get("post_review_action")
    if isinstance(post_review_action, str) and post_review_action:
        return False
    stages = issue_entry.get("stages")
    if not isinstance(stages, list) or not stages:
        return False
    last_stage = stages[-1]
    if (
        not isinstance(last_stage, dict)
        or last_stage.get("stage_name") != "review"
        or last_stage.get("status") != "completed"
    ):
        return False
    current_cycle_value = issue_entry.get("current_issue_cycle", 1)
    current_cycle = (
        int(current_cycle_value)
        if isinstance(current_cycle_value, (int, float, str))
        else 1
    )
    last_review_cycle_value = last_stage.get("cycle_number", current_cycle)
    last_review_cycle = (
        int(last_review_cycle_value)
        if isinstance(last_review_cycle_value, (int, float, str))
        else current_cycle
    )
    effective_cycle = max(current_cycle, last_review_cycle)
    return effective_cycle >= max_issue_cycles


def resolve_resume_issue_identity(
    issue_file: Path,
    *,
    issue_heading: object,
    issue_title: str,
    issue_ref: IssueProviderRef | None,
) -> tuple[str, str]:
    sections = parse_issue_sections(issue_file)
    whole_file_text = issue_file.read_text(encoding="utf-8")
    whole_file_heading, whole_file_title = issue_heading_title(whole_file_text)
    plain_whole_file_title = whole_file_heading.lstrip("#").strip()
    if isinstance(issue_heading, str) and issue_heading:
        for section in sections:
            if section.title == issue_heading:
                return issue_heading_title(section.text)
        if whole_file_heading == issue_heading:
            return whole_file_heading, whole_file_title
    for section in sections:
        section_heading, section_title = issue_heading_title(section.text)
        if section_title == issue_title:
            return section_heading, section_title
    if whole_file_title == issue_title or plain_whole_file_title == issue_title:
        return whole_file_heading, whole_file_title
    if issue_ref is None:
        raise ResumeValidationError(
            "resume_issue_title_mismatch",
            "manifest selected issue title no longer exists in configured issue file",
        )
    if isinstance(issue_heading, str) and issue_heading:
        heading_prefix = issue_heading.split(":", 1)[0].strip()
        prefix_matches = [
            section
            for section in sections
            if section.title.split(":", 1)[0].strip() == heading_prefix
        ]
        if len(prefix_matches) == 1:
            return issue_heading_title(prefix_matches[0].text)
    if len(sections) == 1:
        return issue_heading_title(sections[0].text)
    raise ResumeValidationError(
        "resume_issue_title_mismatch",
        "provider-backed manifest issue could not be resolved after title change",
    )


def issue_heading_title(issue_text: str) -> tuple[str, str]:
    issue_heading = issue_text.splitlines()[0]
    if ": " not in issue_heading:
        return issue_heading, issue_heading
    return issue_heading, issue_heading.split(": ", 1)[1]


def sync_execution_issue_file(
    source_issue_file: Path, execution_issue_file: Path
) -> None:
    execution_issue_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_issue_file, execution_issue_file)


def sync_provider_backed_execution_issue_heading(
    *,
    execution_issue_file: Path,
    issue_heading: str,
    issue_title: str,
    stored_issue_heading: object,
    issue_ref: IssueProviderRef,
) -> None:
    execution_issue_heading, _resolved_issue_title = resolve_resume_issue_identity(
        execution_issue_file,
        issue_heading=stored_issue_heading,
        issue_title=issue_title,
        issue_ref=issue_ref,
    )
    if execution_issue_heading == issue_heading:
        return

    lines = execution_issue_file.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\n") != execution_issue_heading:
            continue
        lines[index] = issue_heading + ("\n" if line.endswith("\n") else "")
        execution_issue_file.write_text("".join(lines), encoding="utf-8")
        return

    raise ResumeValidationError(
        "resume_issue_title_mismatch",
        "manifest selected issue title no longer exists in execution issue file",
    )


def load_resume_issue_text(
    issue_file: Path,
    issue_heading: str,
    *,
    issue_title: str,
    stored_issue_heading: object,
    issue_ref: IssueProviderRef | None,
) -> str:
    issue_text = extract_issue_by_title(issue_file, issue_heading)
    if issue_text is None:
        whole_file_text = issue_file.read_text(encoding="utf-8")
        first_line = whole_file_text.splitlines()[0:1]
        if first_line and first_line[0] == issue_heading:
            return whole_file_text
    if issue_text is None and issue_ref is not None:
        execution_issue_heading, _execution_issue_title = resolve_resume_issue_identity(
            issue_file,
            issue_heading=stored_issue_heading,
            issue_title=issue_title,
            issue_ref=issue_ref,
        )
        issue_text = extract_issue_by_title(issue_file, execution_issue_heading)
        if issue_text is None:
            whole_file_text = issue_file.read_text(encoding="utf-8")
            first_line = whole_file_text.splitlines()[0:1]
            if first_line and first_line[0] == execution_issue_heading:
                return whole_file_text
    if issue_text is None:
        raise ResumeValidationError(
            "resume_issue_title_mismatch",
            "manifest selected issue title no longer exists in execution issue file",
        )
    return issue_text


def _resume_provider_claim(
    claim: Callable[[IssueProviderRef], None],
    issue_ref: IssueProviderRef,
    *,
    unavailable_error: type[IssueLifecycleError],
) -> IssueClaimResult:
    try:
        claim(issue_ref)
    except unavailable_error as error:
        return IssueClaimResult(status="unavailable", reason=error.message)
    return IssueClaimResult(status="claimed")


def _resume_jira_provider_claim(
    provider: object,
    issue_ref: IssueProviderRef,
) -> IssueClaimResult:
    try:
        cast(Any, provider).claim(issue_ref)
    except IssueLifecycleError as error:
        return IssueClaimResult(status="unavailable", reason=error.message)
    return IssueClaimResult(status="claimed")


def _validated_resume_provider_lifecycle(
    *,
    issue_ref: IssueProviderRef,
    resume_state: StageState,
    labels: tuple[str, ...],
    claim_label: str,
    done_label: str,
    claim: Callable[[], IssueClaimResult],
    complete: Callable[[], None],
    publish_result: Callable[[CompletionPublication], None],
) -> IssueLifecycle:
    if done_label in labels:
        raise ResumeValidationError(
            "resume_issue_done",
            "provider issue "
            f"{issue_ref.display_ref} is already marked done and cannot be resumed",
        )
    if resume_state == "selected":
        if claim_label not in labels:
            raise ResumeValidationError(
                "resume_issue_unclaimed",
                "provider issue "
                f"{issue_ref.display_ref} no longer has claim label {claim_label!r} "
                "owned by resumed run",
            )
        return IssueLifecycle(
            claim=lambda: IssueClaimResult(status="claimed"),
            complete=complete,
            publish_result=publish_result,
        )
    return IssueLifecycle(claim=claim, complete=complete, publish_result=publish_result)


def resume_provider_issue_lifecycle(
    config: Config,
    *,
    issue_ref: IssueProviderRef,
    resume_state: StageState,
) -> IssueLifecycle:
    if config.issue_source.github is not None:
        from jeeves_core.providers.github import (
            GitHubIssueProvider,
            github_provider_error_message,
        )
        from jeeves_core.providers.github import (
            IssueUnavailableError as GitHubIssueUnavailableError,
        )

        provider = GitHubIssueProvider(config.issue_source)
        try:
            github_issue = provider.get_issue(issue_ref)
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                github_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=github_issue.labels,
            claim_label=config.issue_source.github.claim_label,
            done_label=config.issue_source.github.done_label,
            claim=lambda: _resume_provider_claim(
                provider.claim,
                issue_ref,
                unavailable_error=GitHubIssueUnavailableError,
            ),
            complete=lambda: provider.complete(issue_ref),
            publish_result=lambda publication: provider.publish_result(
                issue_ref, publication
            ),
        )

    if config.issue_source.forgejo is not None:
        from jeeves_core.providers.forgejo import (
            ForgejoIssueProvider,
            forgejo_provider_error_message,
        )
        from jeeves_core.providers.forgejo import (
            IssueUnavailableError as ForgejoIssueUnavailableError,
        )

        forgejo_provider = ForgejoIssueProvider(config.issue_source)
        try:
            forgejo_issue = forgejo_provider.get_issue(issue_ref)
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                forgejo_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=forgejo_issue.labels,
            claim_label=config.issue_source.forgejo.claim_label,
            done_label=config.issue_source.forgejo.done_label,
            claim=lambda: _resume_provider_claim(
                forgejo_provider.claim,
                issue_ref,
                unavailable_error=ForgejoIssueUnavailableError,
            ),
            complete=lambda: forgejo_provider.complete(issue_ref),
            publish_result=lambda publication: forgejo_provider.publish_result(
                issue_ref, publication
            ),
        )

    if config.issue_source.jira is not None:
        from jeeves_core.providers.jira import (
            JiraIssueProvider,
            jira_provider_error_message,
        )

        try:
            jira_provider = JiraIssueProvider(config.issue_source)
            jira_issue = jira_provider.fetch_issue(issue_ref)
        except ValueError as error:
            raise ResumeValidationError("missing_credentials", str(error)) from error
        except ProviderHttpError as error:
            raise ResumeValidationError(
                error.classification,
                jira_provider_error_message(error),
            ) from error
        except IssueLifecycleError as error:
            raise ResumeValidationError(error.classification, error.message) from error
        return _validated_resume_provider_lifecycle(
            issue_ref=issue_ref,
            resume_state=resume_state,
            labels=jira_issue.labels,
            claim_label=config.issue_source.jira.claim_label,
            done_label=config.issue_source.jira.done_label,
            claim=lambda: _resume_jira_provider_claim(jira_provider, issue_ref),
            complete=lambda: jira_provider.complete(issue_ref),
            publish_result=lambda publication: jira_provider.publish_result(
                issue_ref, publication
            ),
        )

    raise ResumeValidationError(
        "resume_manifest_invalid",
        "provider-backed manifest issue does not match configured issue source",
    )


def validate_resume_plan(
    config: Config,
    manifest: RunManifest,
    *,
    git_runtime: GitRuntimeContext,
    record_issue_failure: Callable[..., None],
    sync_issue_file: bool = True,
) -> ResumePlan:
    if not manifest.selected_issues:
        raise ResumeValidationError(
            "resume_no_selected_issue",
            "manifest does not contain a selected issue to resume",
        )

    current_repository_root = cast(
        Path,
        git_runtime.invoke_reader(git_runtime.current_repository_root, manifest.cwd),
    )
    if current_repository_root != manifest.repository_root.resolve():
        raise ResumeValidationError(
            "resume_repository_mismatch",
            "current repository root does not match manifest repository root",
        )

    recorded_quality_gates = manifest.data.get("quality_gate_config", [])
    if not isinstance(recorded_quality_gates, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest quality gate config is invalid",
        )
    if (
        tuple(str(item) for item in recorded_quality_gates)
        != config.runtime.quality_gates
    ):
        raise ResumeValidationError(
            "resume_config_mismatch",
            "configured quality gates do not match manifest quality gate config",
        )

    issue_entry = manifest.selected_issues[-1]
    if (
        "max_issue_cycles" in issue_entry
        and manifest.issue_max_cycles(len(manifest.selected_issues) - 1)
        != config.runtime.max_issue_cycles
    ):
        raise ResumeValidationError(
            "resume_config_mismatch",
            "configured max issue cycles do not match manifest selected issue budget",
        )
    issue_index = len(manifest.selected_issues) - 1
    post_review_action = manifest.issue_post_review_action(issue_index)
    post_review_target_cycle = manifest.issue_post_review_target_cycle(issue_index)
    current_state = issue_entry.get("current_state")
    open_acceptance_count = issue_open_acceptance_count(manifest, issue_index)
    max_issue_cycles = manifest.issue_max_cycles(issue_index)
    if (
        current_state in {"review_done", "review_skipped"}
        and post_review_action is None
    ):
        inferred_intent = infer_missing_post_review_intent(
            issue_entry,
            open_acceptance_count=open_acceptance_count,
            max_issue_cycles=max_issue_cycles,
        )
        if inferred_intent is not None:
            post_review_action, post_review_target_cycle = inferred_intent
            manifest.record_post_review_action(
                issue_index,
                action=post_review_action,
                target_cycle=post_review_target_cycle,
            )
        elif review_done_gap_reached_issue_cycle_cap(
            issue_entry,
            open_acceptance_count=open_acceptance_count,
            max_issue_cycles=max_issue_cycles,
        ):
            cycle_number = manifest.issue_current_cycle(issue_index)
            failure_message = issue_cycle_exhaustion_message(
                issue_title=str(issue_entry.get("issue_title") or ""),
                cycle_number=cycle_number,
                max_issue_cycles=max_issue_cycles,
                open_count=open_acceptance_count,
            )
            record_issue_failure(
                manifest,
                issue_index,
                failure_category="issue_cycle_limit_reached",
                failure_message=failure_message,
            )
            manifest.record_issue_state(issue_index, "failed")
            raise ResumeValidationError("issue_cycle_limit_reached", failure_message)
    if (
        current_state == "review_skipped"
        and open_acceptance_count == 0
        and post_review_action not in FINALIZATION_POST_REVIEW_ACTIONS
    ):
        raise ResumeValidationError(
            "resume_not_needed",
            "manifest already reached completed skipped-review state",
        )
    if (
        current_state == "commit_done"
        or (
            current_state == "review_done"
            and open_acceptance_count == 0
            and post_review_action not in FINALIZATION_POST_REVIEW_ACTIONS
            and issue_entry.get("commit_hash")
        )
    ):
        raise ResumeValidationError(
            "resume_not_needed",
            "manifest already reached completed commit state",
        )
    if (
        current_state == "review_done"
        and open_acceptance_count == 0
        and post_review_action not in FINALIZATION_POST_REVIEW_ACTIONS
    ):
        if not manifest.issue_implementation_changed_files(issue_index):
            raise ResumeValidationError(
                "resume_not_needed",
                "manifest already reached completed review state",
            )

    issue_file_value = issue_entry.get("execution_issue_file") or issue_entry.get(
        "issue_file"
    )
    issue_title_value = issue_entry.get("issue_title")
    iteration_number_value = issue_entry.get("iteration_number")
    selected_branch = issue_entry.get("selected_branch")
    selected_commit = issue_entry.get("selected_commit")
    if not isinstance(issue_file_value, str) or not isinstance(issue_title_value, str):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing issue file or title",
        )
    if not isinstance(iteration_number_value, int):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing iteration number",
        )
    if not isinstance(selected_branch, str) or not isinstance(selected_commit, str):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing selected git state",
        )

    issue_file = manifest.artifact_dir.joinpath(issue_file_value)
    if not issue_file.is_absolute():
        issue_file = manifest.execution_cwd.joinpath(issue_file_value)
    issue_file = issue_file.resolve()

    original_issue_value = issue_entry.get("original_issue_file")
    original_issue_file: Path | None = None
    identity_issue_file = issue_file
    validation_issue_file = issue_file
    if isinstance(original_issue_value, str) and original_issue_value:
        configured_issue_files = [
            path.resolve() for path in config.issue_source.issue_files()
        ]
        original_issue_file = manifest.artifact_dir.joinpath(original_issue_value)
        if not original_issue_file.is_absolute():
            original_issue_file = manifest.cwd.joinpath(original_issue_value)
        original_issue_file = original_issue_file.resolve()
        if original_issue_file not in configured_issue_files:
            raise ResumeValidationError(
                "resume_issue_file_mismatch",
                "configured issue file does not match manifest selected issue file",
            )
        identity_issue_file = original_issue_file
        validation_issue_file = original_issue_file

    issue_id_value = issue_entry.get("issue_id")
    if not isinstance(issue_id_value, str) or not issue_id_value:
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing issue identity metadata",
        )
    stored_issue_heading = issue_entry.get("issue_heading")
    issue_ref = issue_provider_ref_from_mapping(issue_entry.get("provider_ref"))
    source_url = issue_entry.get("source_url")
    issue_heading, resolved_issue_title = resolve_resume_issue_identity(
        validation_issue_file,
        issue_heading=stored_issue_heading,
        issue_title=issue_title_value,
        issue_ref=issue_ref,
    )
    identity_title = resolved_issue_title
    identity_file_for_check = identity_issue_file
    group_entry = issue_entry.get("issue_group")
    if isinstance(group_entry, dict):
        current_atomic_task_id = group_entry.get("current_atomic_task_id")
        parent_issue_file_value = group_entry.get("parent_issue_file")
        parent_issue_title_value = group_entry.get("parent_issue_title")
        if (
            isinstance(current_atomic_task_id, str)
            and current_atomic_task_id
            and current_atomic_task_id != issue_id_value
            and isinstance(parent_issue_file_value, str)
            and parent_issue_file_value
            and isinstance(parent_issue_title_value, str)
            and parent_issue_title_value
        ):
            parent_identity_file = manifest.artifact_dir.joinpath(
                parent_issue_file_value
            )
            if not parent_identity_file.is_absolute():
                parent_identity_file = manifest.cwd.joinpath(parent_issue_file_value)
            parent_identity_file = parent_identity_file.resolve()
            _parent_heading, parent_identity_title = resolve_resume_issue_identity(
                parent_identity_file,
                issue_heading=None,
                issue_title=parent_issue_title_value,
                issue_ref=issue_ref,
            )
            identity_file_for_check = parent_identity_file
            identity_title = parent_identity_title
    if issue_id_value != issue_identity_key(
        identity_file_for_check,
        identity_title,
        issue_ref=issue_ref,
    ):
        raise ResumeValidationError(
            "resume_issue_identity_mismatch",
            "manifest selected issue identity no longer matches configured issue file",
        )

    issue_provider_type_value = issue_entry.get("issue_provider_type")
    issue_source_ref_value = issue_entry.get("issue_source_ref")
    issue_provider_type = (
        issue_provider_type_value
        if isinstance(issue_provider_type_value, str) and issue_provider_type_value
        else "local"
    )
    remote_provider_backed = (
        issue_ref is not None
        and original_issue_file is None
        and issue_provider_type != "local"
    )
    issue_work_context = IssueWorkContext(
        provider_type=issue_provider_type,
        source_display_ref=(
            issue_source_ref_value
            if isinstance(issue_source_ref_value, str) and issue_source_ref_value
            else str(original_issue_file or issue_file)
        ),
        editable_workfile=issue_file,
        source_issue_file=None
        if remote_provider_backed
        else original_issue_file or issue_file,
        provider_ref=None if issue_ref is None else issue_ref.stable_key,
        mode="remote" if remote_provider_backed else "local",
    )

    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        raise ResumeValidationError(
            "resume_manifest_invalid",
            "manifest selected issue is missing stage records",
        )

    (
        resume_state,
        start_stage_index,
        inferred_post_review_action,
        inferred_post_review_target_cycle,
    ) = infer_resume_target(manifest, issue_index, issue_entry)
    effective_post_review_action = cast(
        PostReviewAction | None,
        post_review_action or inferred_post_review_action,
    )
    implementation_changed_files = manifest.issue_implementation_changed_files(
        issue_index
    )
    background_issue_paths = background_issue_source_paths(
        config.issue_source,
        repository_root=manifest.repository_root,
        cwd=manifest.execution_cwd,
        selected_paths=allowed_dirty_issue_paths(issue_entry),
    )
    allowed_resume_dirty_paths = (
        (
            *allowed_dirty_issue_paths(issue_entry),
            *implementation_changed_files,
            *owned_dirty_issue_paths(manifest, issue_index),
            *background_issue_paths,
        )
        if resume_state != "selected"
        else (*allowed_dirty_issue_paths(issue_entry), *background_issue_paths)
    )
    if effective_post_review_action == "advance_cycle":
        allowed_resume_dirty_paths = tuple(
            dict.fromkeys(
                (
                    *allowed_resume_dirty_paths,
                    *owned_dirty_issue_paths(manifest, issue_index),
                    *background_issue_paths,
                )
            )
        )
    ensure_clean_worktree(
        manifest.repository_root,
        manifest.execution_cwd,
        when="before resume",
        allowed_dirty_paths=allowed_resume_dirty_paths,
    )
    if current_state == "review_done":
        inferred_post_review_action = cast(PostReviewAction | None, post_review_action)
        inferred_post_review_target_cycle = post_review_target_cycle
    issue_lifecycle = IssueLifecycle()
    current_branch, current_commit = git_runtime.read_current_context(
        manifest.execution_cwd
    )
    base_commit = manifest.issue_base_commit(issue_index)
    if resume_state != "selected" and base_commit is not None:
        expected_files = implementation_changed_files
        if effective_post_review_action == "advance_cycle":
            owned_paths = []
            for raw_path in owned_dirty_issue_paths(manifest, issue_index):
                path = Path(raw_path)
                if path.is_absolute():
                    try:
                        path = path.relative_to(manifest.execution_cwd)
                    except ValueError:
                        pass
                owned_paths.append(path.as_posix())
            expected_files = tuple(
                dict.fromkeys(
                    (*expected_files, *owned_paths)
                )
            )
        ensure_changed_files_match(
            manifest.repository_root,
            manifest.execution_cwd,
            base_commit=base_commit,
            expected_files=expected_files,
            when="before resume",
            ignored_paths=background_issue_paths,
        )

    if resume_state == "selected":
        if current_branch != selected_branch or current_commit != selected_commit:
            raise ResumeValidationError(
                "resume_git_state_mismatch",
                "current branch or commit no longer matches manifest selection state",
            )
    else:
        implementation_branch = issue_entry.get("implementation_branch")
        if not isinstance(implementation_branch, str) or not implementation_branch:
            raise ResumeValidationError(
                "resume_manifest_invalid",
                "manifest is missing implementation branch for review resume",
            )
        branch_matches = current_branch == implementation_branch
        detached_head_matches = not current_branch and git_branch_exists(
            current_repository_root, implementation_branch
        )
        if not branch_matches and not detached_head_matches:
            raise ResumeValidationError(
                "resume_git_state_mismatch",
                "current branch no longer matches manifest implementation state",
            )

    if (
        sync_issue_file
        and resume_state == "selected"
        and not stages
        and issue_file != validation_issue_file
    ):
        sync_execution_issue_file(validation_issue_file, issue_file)

    if (
        sync_issue_file
        and issue_ref is not None
        and issue_file != validation_issue_file
        and not (resume_state == "selected" and not stages)
    ):
        sync_provider_backed_execution_issue_heading(
            execution_issue_file=issue_file,
            issue_heading=issue_heading,
            issue_title=issue_title_value,
            stored_issue_heading=stored_issue_heading,
            issue_ref=issue_ref,
        )

    issue_text_file = (
        validation_issue_file
        if resume_state == "selected" and not stages
        else issue_file
    )
    issue_text = load_resume_issue_text(
        issue_text_file,
        issue_heading,
        issue_title=issue_title_value,
        stored_issue_heading=stored_issue_heading,
        issue_ref=issue_ref,
    )
    if remote_provider_backed and issue_ref is not None:
        issue_lifecycle = resume_provider_issue_lifecycle(
            config,
            issue_ref=issue_ref,
            resume_state=resume_state,
        )
    elif config.issue_source.publish_result_enabled:
        issue_lifecycle = configured_local_issue_lifecycle(
            config,
            issue_file=issue_file,
            issue_heading=issue_heading,
        )

    return ResumePlan(
        issue_index=len(manifest.selected_issues) - 1,
        iteration_number=iteration_number_value,
        issue_file=issue_file,
        issue_work_context=issue_work_context,
        issue_heading=issue_heading,
        issue_title=resolved_issue_title,
        issue_text=issue_text,
        issue_ref=issue_ref,
        source_url=source_url if isinstance(source_url, str) else None,
        start_stage_index=start_stage_index,
        resume_state=resume_state,
        issue_lifecycle=issue_lifecycle,
        post_review_action=inferred_post_review_action,
        post_review_target_cycle=inferred_post_review_target_cycle,
    )
