from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.core.errors import die
from jeeves_core.persistence.run_manifest import RunManifest

ISSUE_WORKFILE_SNAPSHOT_ARTIFACT = "issue_workfile"


@dataclass(frozen=True)
class WorktreeGitState:
    branch: str
    commit: str
    status_entries: tuple[str, ...]


def _git(
    repository_root: Path,
    args: list[str],
    *,
    cwd: Path,
    check: bool,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        check=check,
        cwd=cwd,
        text=True,
    )


def _normalize_lines(output: str) -> tuple[str, ...]:
    return tuple(line.rstrip() for line in output.splitlines() if line.rstrip())


def _status_entry_paths(entry: str) -> tuple[str, ...]:
    if len(entry) < 4:
        return ()
    raw_paths = entry[3:]
    if not raw_paths:
        return ()
    if " -> " not in raw_paths:
        return (raw_paths,)
    return tuple(part for part in raw_paths.split(" -> ") if part)


def _unexpected_status_entries(
    status_entries: tuple[str, ...],
    *,
    allowed_dirty_paths: frozenset[str],
) -> tuple[str, ...]:
    if not allowed_dirty_paths:
        return status_entries
    unexpected: list[str] = []
    for entry in status_entries:
        entry_paths = _status_entry_paths(entry)
        if not entry_paths or any(
            path not in allowed_dirty_paths for path in entry_paths
        ):
            unexpected.append(entry)
    return tuple(unexpected)


def _normalize_allowed_dirty_paths(
    paths: Iterable[str],
    *,
    repository_root: Path,
    cwd: Path,
) -> frozenset[str]:
    normalized: set[str] = set()
    resolved_repository_root = repository_root.resolve()
    resolved_cwd = cwd.resolve()
    for raw_path in paths:
        if not raw_path:
            continue
        normalized.add(raw_path)
        path = Path(raw_path)
        if path.is_absolute():
            for root in (resolved_cwd, resolved_repository_root):
                try:
                    normalized.add(path.resolve().relative_to(root).as_posix())
                except ValueError:
                    continue
        else:
            normalized.add(path.as_posix())
    return frozenset(normalized)


def _resolve_path_candidates(
    path: Path,
    *,
    repository_root: Path,
    cwd: Path,
) -> tuple[Path, ...]:
    if path.is_absolute():
        return (path.resolve(),)
    candidates: list[Path] = []
    for root in (cwd.resolve(), repository_root.resolve()):
        candidate = (root / path).resolve()
        if candidate not in candidates:
            candidates.append(candidate)
    return tuple(candidates)


def _filter_normalized_paths(
    paths: Iterable[str],
    *,
    ignored_paths: Iterable[str],
    repository_root: Path,
    cwd: Path,
) -> tuple[str, ...]:
    normalized_ignored_paths = _normalize_allowed_dirty_paths(
        ignored_paths,
        repository_root=repository_root,
        cwd=cwd,
    )
    if not normalized_ignored_paths:
        return tuple(paths)
    return tuple(path for path in paths if path not in normalized_ignored_paths)


def background_issue_source_paths(
    issue_source: IssueSourceConfig,
    *,
    repository_root: Path,
    cwd: Path,
    selected_paths: Iterable[str | Path] = (),
) -> tuple[str, ...]:
    if issue_source.provider_kind != "local_dir" or issue_source.issues_dir is None:
        return ()
    selected_normalized_paths = _normalize_allowed_dirty_paths(
        [str(path) for path in selected_paths],
        repository_root=repository_root,
        cwd=cwd,
    )
    visible_paths: list[str] = []
    seen: set[str] = set()
    for issue_dir in _resolve_path_candidates(
        issue_source.issues_dir,
        repository_root=repository_root,
        cwd=cwd,
    ):
        if not issue_dir.is_dir():
            continue
        for issue_path in sorted(issue_dir.iterdir()):
            if not issue_path.is_file() or not os.access(issue_path, os.R_OK):
                continue
            normalized_issue_path = _normalize_allowed_dirty_paths(
                (str(issue_path),),
                repository_root=repository_root,
                cwd=cwd,
            )
            if normalized_issue_path & selected_normalized_paths:
                continue
            resolved_path = str(issue_path.resolve())
            if resolved_path in seen:
                continue
            seen.add(resolved_path)
            visible_paths.append(resolved_path)
    return tuple(visible_paths)


def allowed_dirty_issue_paths(issue_entry: Mapping[str, object]) -> tuple[str, ...]:
    paths: list[str] = []
    for key in ("execution_issue_file", "workfile_path", "issue_file"):
        value = issue_entry.get(key)
        if isinstance(value, str) and value and value not in paths:
            paths.append(value)
    return tuple(paths)


def _matching_snapshot_paths(
    raw_path: str,
    *,
    repository_root: Path,
    cwd: Path,
    snapshot_path: Path,
) -> bool:
    path = Path(raw_path)
    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.extend((repository_root / path, cwd / path))
    snapshot_text = snapshot_path.read_text(encoding="utf-8")
    for candidate in candidates:
        try:
            if candidate.read_text(encoding="utf-8") == snapshot_text:
                return True
        except OSError:
            continue
    return False


def owned_dirty_issue_paths(manifest: RunManifest, issue_index: int) -> tuple[str, ...]:
    if manifest.issue_post_review_action(issue_index) != "advance_cycle":
        return ()
    issue_entry = manifest.selected_issues[issue_index]
    allowed_paths = allowed_dirty_issue_paths(issue_entry)
    if not allowed_paths:
        return ()
    snapshot_path = manifest.stage_artifact_path(
        issue_index,
        "review",
        ISSUE_WORKFILE_SNAPSHOT_ARTIFACT,
    )
    if snapshot_path is None or not snapshot_path.is_file():
        return ()
    return tuple(
        raw_path
        for raw_path in allowed_paths
        if _matching_snapshot_paths(
            raw_path,
            repository_root=manifest.repository_root,
            cwd=manifest.execution_cwd,
            snapshot_path=snapshot_path,
        )
    )


def _read_git_value(repository_root: Path, cwd: Path, args: list[str]) -> str:
    result = _git(repository_root, args, cwd=cwd, check=False)
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def read_worktree_git_state(repository_root: Path, cwd: Path) -> WorktreeGitState:
    resolved_cwd = cwd.resolve()
    branch = _read_git_value(
        repository_root,
        resolved_cwd,
        ["branch", "--show-current"],
    )
    commit = _read_git_value(repository_root, resolved_cwd, ["rev-parse", "HEAD"])
    status_result = _git(
        repository_root,
        ["status", "--porcelain=v1", "--untracked-files=all"],
        cwd=resolved_cwd,
        check=False,
    )
    status_entries: tuple[str, ...] = ()
    if status_result.returncode == 0:
        status_entries = _normalize_lines(status_result.stdout)
    return WorktreeGitState(branch=branch, commit=commit, status_entries=status_entries)


def ensure_clean_worktree(
    repository_root: Path,
    cwd: Path,
    *,
    when: str,
    allowed_dirty_paths: Iterable[str] = (),
) -> WorktreeGitState:
    state = read_worktree_git_state(repository_root, cwd)
    unexpected_entries = _unexpected_status_entries(
        state.status_entries,
        allowed_dirty_paths=_normalize_allowed_dirty_paths(
            allowed_dirty_paths,
            repository_root=repository_root,
            cwd=cwd,
        ),
    )
    if unexpected_entries:
        details = "\n".join(unexpected_entries)
        die(
            f"git worktree dirty {when}:\n{details}",
            classification="dirty_worktree",
        )
    return state


def changed_files_since_commit(
    repository_root: Path,
    cwd: Path,
    *,
    base_commit: str,
    ignored_paths: Iterable[str] = (),
) -> tuple[str, ...]:
    if not base_commit:
        return ()
    result = _git(
        repository_root,
        [
            "diff",
            "--name-only",
            "--find-renames",
            base_commit,
        ],
        cwd=cwd.resolve(),
        check=False,
    )
    if result.returncode != 0:
        return ()
    untracked_result = _git(
        repository_root,
        ["ls-files", "--others", "--exclude-standard"],
        cwd=cwd.resolve(),
        check=False,
    )
    untracked_files = (
        _normalize_lines(untracked_result.stdout)
        if untracked_result.returncode == 0
        else ()
    )
    return tuple(
        sorted(
            set(
                _filter_normalized_paths(
                    (*_normalize_lines(result.stdout), *untracked_files),
                    ignored_paths=ignored_paths,
                    repository_root=repository_root,
                    cwd=cwd,
                )
            )
        )
    )


def ensure_changed_files_match(
    repository_root: Path,
    cwd: Path,
    *,
    base_commit: str,
    expected_files: tuple[str, ...],
    when: str,
    ignored_paths: Iterable[str] = (),
) -> tuple[str, ...]:
    current_files = changed_files_since_commit(
        repository_root,
        cwd,
        base_commit=base_commit,
        ignored_paths=ignored_paths,
    )
    if current_files != expected_files:
        expected_text = "\n".join(expected_files) if expected_files else "(none)"
        current_text = "\n".join(current_files) if current_files else "(none)"
        die(
            (
                f"git changed-file snapshot mismatch {when}:\n"
                f"expected:\n{expected_text}\n"
                f"current:\n{current_text}"
            ),
            classification="unexpected_worktree_changes",
        )
    return current_files
