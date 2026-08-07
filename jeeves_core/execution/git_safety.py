from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from jeeves_core.core.errors import die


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
) -> WorktreeGitState:
    state = read_worktree_git_state(repository_root, cwd)
    if state.status_entries:
        details = "\n".join(state.status_entries)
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
) -> tuple[str, ...]:
    if not base_commit:
        return ()
    result = _git(
        repository_root,
        [
            "diff",
            "--name-only",
            "--find-renames",
            f"{base_commit}..HEAD",
        ],
        cwd=cwd.resolve(),
        check=False,
    )
    if result.returncode != 0:
        return ()
    return tuple(sorted(set(_normalize_lines(result.stdout))))


def ensure_changed_files_match(
    repository_root: Path,
    cwd: Path,
    *,
    base_commit: str,
    expected_files: tuple[str, ...],
    when: str,
) -> tuple[str, ...]:
    current_files = changed_files_since_commit(
        repository_root,
        cwd,
        base_commit=base_commit,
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
