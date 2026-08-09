from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jeeves_core.core.errors import die
from jeeves_core.execution.finalization import issue_open_acceptance_count
from jeeves_core.execution.git_safety import (
    allowed_dirty_issue_paths,
    background_issue_source_paths,
    changed_files_since_commit,
    ensure_changed_files_match,
    ensure_clean_worktree,
    read_worktree_git_state,
)
from jeeves_core.execution.prompt_renderer import render_prompt_template
from jeeves_core.persistence.stage_artifacts import StageArtifactStore

if TYPE_CHECKING:
    from jeeves_core.execution.stages import StageDispatchContext
    from jeeves_core.persistence.run_manifest import RunManifest


def _git(
    cwd: Path, args: list[str], *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        check=check,
        cwd=cwd,
        text=True,
    )


def _git_stdout(cwd: Path, args: list[str]) -> str:
    return _git(cwd, args).stdout.strip()


def _current_branch(cwd: Path) -> str:
    return _git_stdout(cwd, ["branch", "--show-current"])


def _current_commit(cwd: Path) -> str:
    return _git_stdout(cwd, ["rev-parse", "HEAD"])


def _head_commit_message(cwd: Path) -> str:
    return _git_stdout(cwd, ["log", "-1", "--pretty=%B"])


def _head_parent(cwd: Path) -> str | None:
    result = _git(cwd, ["rev-parse", "HEAD^"], check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _changed_files_between(
    cwd: Path, base_commit: str, head_commit: str
) -> tuple[str, ...]:
    result = _git(
        cwd,
        ["diff-tree", "--no-commit-id", "--name-only", "-r", base_commit, head_commit],
    )
    return tuple(sorted(line for line in result.stdout.splitlines() if line.strip()))


def _commit_has_trailers(message: str, *, task_id: str, run_id: str) -> bool:
    return f"Jeeves-Task: {task_id}" in message and f"Jeeves-Run: {run_id}" in message


def _latest_completed_report(
    manifest: "RunManifest", issue_index: int, stage_name: str
) -> dict[str, object]:
    issue_entry = manifest.selected_issues[issue_index]
    stages = issue_entry.get("stages")
    if not isinstance(stages, list):
        return {}
    for stage_entry in reversed(stages):
        if not isinstance(stage_entry, dict):
            continue
        if stage_entry.get("stage_name") != stage_name:
            continue
        parsed_report = stage_entry.get("parsed_report")
        return parsed_report if isinstance(parsed_report, dict) else {}
    return {}


def _message_context(
    dispatch_context: "StageDispatchContext", changed_files: tuple[str, ...]
) -> dict[str, object]:
    manifest = dispatch_context.manifest
    issue_entry = manifest.selected_issues[dispatch_context.issue_index]
    implementation_report = _latest_completed_report(
        manifest, dispatch_context.issue_index, "implementation"
    )
    review_report = _latest_completed_report(
        manifest, dispatch_context.issue_index, "review"
    )
    issue_id = str(issue_entry.get("issue_id") or dispatch_context.issue_title)
    recovery_context = dispatch_context.recovery_context
    recovery_summary = "none"
    if recovery_context is not None:
        recovery_summary = (
            f"retry of {recovery_context.stage_name} attempt "
            f"{recovery_context.prior_attempt_number} after "
            f"{recovery_context.prior_status}"
        )
    return {
        "issue_title": dispatch_context.issue_title,
        "changed_files": list(changed_files),
        "implementation_summary": str(
            implementation_report.get("changed_files")
            or issue_entry.get("implementation_work_summary")
            or "none"
        ),
        "review_summary": (
            "findings="
            + str(review_report.get("findings") or "none")
            + "; notes="
            + str(review_report.get("review_notes") or "none")
        ),
        "recovery_context": recovery_summary,
        "task_id": issue_id,
        "run_id": manifest.run_id,
    }


def build_commit_message(
    dispatch_context: "StageDispatchContext", changed_files: tuple[str, ...]
) -> str:
    message = render_prompt_template(
        "commit_message.txt.j2", _message_context(dispatch_context, changed_files)
    ).strip()
    if not message:
        die(
            "commit message template rendered empty message",
            classification="commit_failed",
        )
    return message + "\n"


def build_commit_prompt(
    dispatch_context: "StageDispatchContext", issue_text: str
) -> str:
    del issue_text
    base_commit = dispatch_context.manifest.issue_base_commit(
        dispatch_context.issue_index
    )
    changed_files = (
        dispatch_context.manifest.issue_implementation_changed_files(
            dispatch_context.issue_index
        )
        if base_commit is not None
        else ()
    )
    return build_commit_message(dispatch_context, changed_files)


def _status_fingerprint(
    repository_root: Path,
    cwd: Path,
    *,
    base_commit: str,
    ignored_paths: tuple[str, ...] = (),
) -> dict[str, object]:
    state = read_worktree_git_state(repository_root, cwd)
    return {
        "branch": state.branch,
        "head": state.commit,
        "status_entries": list(state.status_entries),
        "changed_files": list(
            changed_files_since_commit(
                repository_root,
                cwd,
                base_commit=base_commit,
                ignored_paths=ignored_paths,
            )
        ),
    }


def _write_commit_intent(
    dispatch_context: "StageDispatchContext",
    *,
    base_commit: str,
    changed_files: tuple[str, ...],
    message: str,
) -> Path:
    store = StageArtifactStore(dispatch_context.output_file.parent)
    issue_entry = dispatch_context.manifest.selected_issues[
        dispatch_context.issue_index
    ]
    background_issue_paths = background_issue_source_paths(
        dispatch_context.config.issue_source,
        repository_root=dispatch_context.manifest.repository_root,
        cwd=dispatch_context.manifest.execution_cwd,
        selected_paths=allowed_dirty_issue_paths(issue_entry),
    )
    intent_path = store.write_json(
        "commit-intent.json",
        {
            "task_id": dispatch_context.manifest.selected_issues[
                dispatch_context.issue_index
            ].get("issue_id"),
            "run_id": dispatch_context.manifest.run_id,
            "base_commit": base_commit,
            "changed_files": list(changed_files),
            "message": message,
            "fingerprint": _status_fingerprint(
                dispatch_context.manifest.repository_root,
                dispatch_context.manifest.execution_cwd,
                base_commit=base_commit,
                ignored_paths=background_issue_paths,
            ),
        },
        atomic=True,
    )
    dispatch_context.manifest.record_stage_artifact(
        dispatch_context.issue_index,
        stage_name="commit",
        artifact_name="commit_intent",
        artifact_path=intent_path,
    )
    return intent_path


def _record_commit_result(
    dispatch_context: "StageDispatchContext",
    *,
    commit_hash: str,
    branch: str,
    changed_files: tuple[str, ...],
    message: str,
    intent_path: Path,
    message_path: Path,
) -> None:
    dispatch_context.manifest.record_stage_artifact(
        dispatch_context.issue_index,
        stage_name="commit",
        artifact_name="commit_message",
        artifact_path=message_path,
    )
    dispatch_context.manifest.record_commit_result(
        dispatch_context.issue_index,
        commit_hash=commit_hash,
        branch=branch,
        changed_files=changed_files,
        commit_message=message,
        artifact_paths={
            "commit_intent": intent_path,
            "commit_message": message_path,
        },
    )


def _resume_matching_head(
    dispatch_context: "StageDispatchContext",
    *,
    base_commit: str,
    expected_files: tuple[str, ...],
    message: str,
    intent_path: Path,
    message_path: Path,
) -> str | None:
    cwd = dispatch_context.manifest.execution_cwd
    issue_entry = dispatch_context.manifest.selected_issues[
        dispatch_context.issue_index
    ]
    background_issue_paths = background_issue_source_paths(
        dispatch_context.config.issue_source,
        repository_root=dispatch_context.manifest.repository_root,
        cwd=cwd,
        selected_paths=allowed_dirty_issue_paths(issue_entry),
    )
    head = _current_commit(cwd)
    task_id = str(issue_entry.get("issue_id") or dispatch_context.issue_title)
    if _head_parent(cwd) != base_commit:
        return None
    if _changed_files_between(cwd, base_commit, head) != expected_files:
        return None
    head_message = _head_commit_message(cwd)
    if not _commit_has_trailers(
        head_message, task_id=task_id, run_id=dispatch_context.manifest.run_id
    ):
        return None
    _record_commit_result(
        dispatch_context,
        commit_hash=head,
        branch=_current_branch(cwd),
        changed_files=expected_files,
        message=message,
        intent_path=intent_path,
        message_path=message_path,
    )
    ensure_clean_worktree(
        dispatch_context.manifest.repository_root,
        cwd,
        when="after commit resume detection",
        allowed_dirty_paths=background_issue_paths,
    )
    return head


def run_commit_stage(dispatch_context: "StageDispatchContext") -> str:
    manifest = dispatch_context.manifest
    issue_index = dispatch_context.issue_index
    if issue_open_acceptance_count(manifest, issue_index) != 0:
        die(
            "commit stage reached while acceptance or review notices remain open",
            classification="commit_blocked_by_review",
            issue_title=dispatch_context.issue_title,
            stage="commit",
        )
    expected_files = manifest.issue_implementation_changed_files(issue_index)
    if not expected_files:
        return "Procedural stage completed: commit skipped (no owned changed files)"
    base_commit = manifest.issue_base_commit(issue_index)
    if base_commit is None:
        die(
            "manifest missing base commit for commit stage",
            classification="commit_failed",
        )
    issue_entry = manifest.selected_issues[issue_index]
    background_issue_paths = background_issue_source_paths(
        dispatch_context.config.issue_source,
        repository_root=manifest.repository_root,
        cwd=manifest.execution_cwd,
        selected_paths=allowed_dirty_issue_paths(issue_entry),
    )
    ensure_changed_files_match(
        manifest.repository_root,
        manifest.execution_cwd,
        base_commit=base_commit,
        expected_files=expected_files,
        when="before commit",
        ignored_paths=background_issue_paths,
    )
    ensure_clean_worktree(
        manifest.repository_root,
        manifest.execution_cwd,
        when="before commit",
        allowed_dirty_paths=(*expected_files, *background_issue_paths),
    )
    message = build_commit_message(dispatch_context, expected_files)
    message_path = StageArtifactStore(dispatch_context.output_file.parent).write_text(
        "commit-message.txt", message, atomic=True
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name="commit",
        artifact_name="commit_message",
        artifact_path=message_path,
    )
    intent_path = _write_commit_intent(
        dispatch_context,
        base_commit=base_commit,
        changed_files=expected_files,
        message=message,
    )
    resumed_commit = _resume_matching_head(
        dispatch_context,
        base_commit=base_commit,
        expected_files=expected_files,
        message=message,
        intent_path=intent_path,
        message_path=message_path,
    )
    if resumed_commit is not None:
        return f"Procedural stage completed: commit already created {resumed_commit}"

    cwd = manifest.execution_cwd
    _git(cwd, ["add", "--", *expected_files])
    commit_result = _git(cwd, ["commit", "-F", str(message_path)], check=False)
    if commit_result.returncode != 0:
        details = commit_result.stderr.strip() or commit_result.stdout.strip()
        die(
            f"git commit failed: {details}",
            classification="commit_failed",
            issue_title=dispatch_context.issue_title,
            stage="commit",
        )
    commit_hash = _current_commit(cwd)
    _record_commit_result(
        dispatch_context,
        commit_hash=commit_hash,
        branch=_current_branch(cwd),
        changed_files=expected_files,
        message=message,
        intent_path=intent_path,
        message_path=message_path,
    )
    ensure_clean_worktree(
        manifest.repository_root,
        cwd,
        when="after commit",
        allowed_dirty_paths=background_issue_paths,
    )
    return f"Procedural stage completed: commit {commit_hash}"


def commit_stage_input_payload(
    dispatch_context: "StageDispatchContext",
) -> dict[str, Any]:
    return {
        "attempt_number": dispatch_context.attempt_number,
        "cycle_number": dispatch_context.manifest.issue_current_cycle(
            dispatch_context.issue_index
        ),
        "issue_file": str(dispatch_context.issue_file),
        "issue_heading": dispatch_context.issue_heading,
        "issue_title": dispatch_context.issue_title,
        "iteration_number": dispatch_context.iteration_number,
        "selected_model": dispatch_context.config.opencode.model_for_stage(
            "commit_message"
        ),
        "stage_kind": "procedural",
        "stage_name": dispatch_context.stage_name,
    }
