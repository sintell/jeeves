from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RECENT_COMMIT_FALLBACK_LIMIT = 20
_FIELD_SEPARATOR = "\x1f"
_RECORD_SEPARATOR = "\x1e"


@dataclass(frozen=True)
class CommitReportEntry:
    commit_hash: str
    subject: str
    body: str | None = None


@dataclass(frozen=True)
class CommitReport:
    entries: tuple[CommitReportEntry, ...]
    used_fallback: bool


def load_commit_report_cache_state(manifest_path: Path) -> tuple[Path, str | None]:
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    execution_cwd = _execution_cwd_from_manifest(manifest_data, manifest_path.parent)
    return execution_cwd, _git_head_commit(execution_cwd)


def load_commit_report_for_task(
    manifest_path: Path,
    *,
    issue_file: Path,
    provider_issue_id: str | None = None,
    iteration_number: int | None,
    fallback_limit: int = RECENT_COMMIT_FALLBACK_LIMIT,
) -> CommitReport:
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    execution_cwd = _execution_cwd_from_manifest(manifest_data, manifest_path.parent)
    issue_entry = _match_issue_entry(
        manifest_data=manifest_data,
        artifact_dir=manifest_path.parent,
        issue_file=issue_file,
        provider_issue_id=provider_issue_id,
        iteration_number=iteration_number,
    )
    if issue_entry is not None:
        scoped_entries = _task_scoped_entries(execution_cwd, issue_entry)
        if scoped_entries:
            return CommitReport(entries=scoped_entries, used_fallback=False)
    return CommitReport(
        entries=_recent_entries(execution_cwd, fallback_limit),
        used_fallback=True,
    )


def format_commit_report(report: CommitReport) -> str:
    lines = ["Commit report"]
    if report.used_fallback:
        lines.append("Scope: recent commit fallback")
    else:
        lines.append("Scope: task commit history")
    if not report.entries:
        lines.append("No commits found.")
        return "\n".join(lines)

    for entry in report.entries:
        lines.append("")
        lines.append(f"{entry.commit_hash} {entry.subject}")
        if entry.body:
            lines.append(entry.body)
    return "\n".join(lines)


def _execution_cwd_from_manifest(
    manifest_data: dict[str, Any], artifact_dir: Path
) -> Path:
    recorded = manifest_data.get("execution_cwd")
    if not isinstance(recorded, str) or not recorded:
        return artifact_dir
    path = Path(recorded)
    if path.is_absolute():
        return path
    return (artifact_dir / path).resolve()


def _match_issue_entry(
    *,
    manifest_data: dict[str, Any],
    artifact_dir: Path,
    issue_file: Path,
    provider_issue_id: str | None,
    iteration_number: int | None,
) -> dict[str, Any] | None:
    selected_issues = manifest_data.get("selected_issues")
    if not isinstance(selected_issues, list):
        return None

    normalized_issue_file = issue_file.resolve()
    matched_by_provider_without_iteration: dict[str, Any] | None = None
    has_provider_identity_entries = False
    matched_without_iteration: dict[str, Any] | None = None

    if provider_issue_id is not None:
        for issue_entry in reversed(selected_issues):
            if not isinstance(issue_entry, dict):
                continue
            entry_provider_issue_id = issue_entry.get("provider_issue_id")
            if isinstance(entry_provider_issue_id, str) and entry_provider_issue_id:
                has_provider_identity_entries = True
            if entry_provider_issue_id != provider_issue_id:
                continue
            entry_iteration = issue_entry.get("iteration_number")
            if iteration_number is None or entry_iteration == iteration_number:
                return issue_entry
            if matched_by_provider_without_iteration is None:
                matched_by_provider_without_iteration = issue_entry
        if matched_by_provider_without_iteration is not None:
            return matched_by_provider_without_iteration
        if has_provider_identity_entries:
            return None

    for issue_entry in reversed(selected_issues):
        if not isinstance(issue_entry, dict):
            continue
        issue_path = _manifest_issue_path(issue_entry, artifact_dir)
        if issue_path is None or issue_path.resolve() != normalized_issue_file:
            continue
        entry_iteration = issue_entry.get("iteration_number")
        if iteration_number is None or entry_iteration == iteration_number:
            return issue_entry
        if matched_without_iteration is None:
            matched_without_iteration = issue_entry
    return matched_without_iteration


def _manifest_issue_path(
    issue_entry: dict[str, Any], artifact_dir: Path
) -> Path | None:
    for key in ("execution_issue_file", "issue_file"):
        value = issue_entry.get(key)
        if not isinstance(value, str) or not value:
            continue
        path = Path(value)
        if path.is_absolute():
            return path
        return artifact_dir / path
    return None


def _task_scoped_entries(
    execution_cwd: Path, issue_entry: dict[str, Any]
) -> tuple[CommitReportEntry, ...]:
    baseline = issue_entry.get("selected_commit")
    implementation_commit = issue_entry.get("implementation_commit")
    review_commit = issue_entry.get("review_commit")

    if isinstance(baseline, str) and baseline:
        target = (
            review_commit
            if isinstance(review_commit, str) and review_commit
            else None
        )
        if (
            target is None
            and isinstance(implementation_commit, str)
            and implementation_commit
        ):
            target = implementation_commit
        if isinstance(target, str) and target:
            entries = _git_log_entries(
                execution_cwd,
                ["--ancestry-path", f"{baseline}..{target}"],
            )
            if entries:
                return entries

    recorded_commits = []
    if isinstance(review_commit, str) and review_commit:
        recorded_commits.append(review_commit)
    if isinstance(implementation_commit, str) and implementation_commit:
        recorded_commits.append(implementation_commit)
    return _recorded_commit_entries(execution_cwd, recorded_commits)


def _recorded_commit_entries(
    execution_cwd: Path, commits: list[str]
) -> tuple[CommitReportEntry, ...]:
    unique_commits: list[str] = []
    seen: set[str] = set()
    for commit in commits:
        normalized = commit.strip()
        if not normalized or normalized in seen:
            continue
        unique_commits.append(normalized)
        seen.add(normalized)

    entries: list[CommitReportEntry] = []
    for commit in unique_commits:
        entry = _single_commit_entry(execution_cwd, commit)
        if entry is not None:
            entries.append(entry)
    return tuple(entries)


def _recent_entries(
    execution_cwd: Path, fallback_limit: int
) -> tuple[CommitReportEntry, ...]:
    return _git_log_entries(execution_cwd, [f"-n{fallback_limit}"])


def _single_commit_entry(execution_cwd: Path, commit: str) -> CommitReportEntry | None:
    entries = _git_log_entries(execution_cwd, ["-n1", commit])
    if not entries:
        return None
    return entries[0]


def _git_head_commit(execution_cwd: Path) -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
        cwd=execution_cwd,
        text=True,
    )
    if result.returncode != 0:
        return None
    head = result.stdout.strip()
    return head or None


def _git_log_entries(
    execution_cwd: Path, extra_args: list[str]
) -> tuple[CommitReportEntry, ...]:
    result = subprocess.run(
        [
            "git",
            "log",
            "--format=%h%x1f%s%x1f%b%x1e",
            *extra_args,
        ],
        capture_output=True,
        check=False,
        cwd=execution_cwd,
        text=True,
    )
    if result.returncode != 0:
        return ()

    entries: list[CommitReportEntry] = []
    for raw_record in result.stdout.split(_RECORD_SEPARATOR):
        record = raw_record.strip("\n")
        if not record.strip():
            continue
        parts = record.split(_FIELD_SEPARATOR)
        if len(parts) != 3:
            continue
        commit_hash, subject, body = parts
        normalized_body = body.strip() or None
        entries.append(
            CommitReportEntry(
                commit_hash=commit_hash.strip(),
                subject=subject.strip(),
                body=normalized_body,
            )
        )
    return tuple(entries)
