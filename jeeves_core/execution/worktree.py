from __future__ import annotations

import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from jeeves_core.core.config import WorktreeConfig
from jeeves_core.core.errors import die

ISSUE_NUMBER_RE = re.compile(r"^#*\s*Issue\s+(\d+):\s+(.+?)\s*$")
SLUG_PART_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class WorktreeExecution:
    enabled: bool
    original_cwd: Path
    execution_cwd: Path
    repository_root: Path
    worktree_path: Path | None
    branch: str | None
    cleanup: bool
    created: bool

    def map_path(self, path: Path) -> Path:
        try:
            relative = path.resolve().relative_to(self.repository_root)
        except ValueError:
            return path.resolve()
        return (self.execution_cwd / relative).resolve()


def slugify_issue(issue_heading: str) -> str:
    match = ISSUE_NUMBER_RE.match(issue_heading.strip())
    if match is None:
        stem = issue_heading.strip().lstrip("#").strip().lower()
        stem = SLUG_PART_RE.sub("-", stem).strip("-") or "issue"
        return stem[:80]
    issue_number, title = match.groups()
    title_slug = SLUG_PART_RE.sub("-", title.lower()).strip("-") or "task"
    return f"issue-{int(issue_number):03d}-{title_slug}"[:96]


def _git(
    repository_root: Path,
    args: list[str],
    *,
    check: bool,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        capture_output=True,
        check=check,
        cwd=cwd or repository_root,
        text=True,
    )


def _worktree_branch_path(repository_root: Path, branch: str) -> Path | None:
    result = _git(repository_root, ["worktree", "list", "--porcelain"], check=True)
    current_path: Path | None = None
    current_branch: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            if current_branch == branch and current_path is not None:
                return current_path.resolve()
            current_path = Path(line.split(" ", 1)[1]).resolve()
            current_branch = None
            continue
        if line.startswith("branch refs/heads/"):
            current_branch = line.removeprefix("branch refs/heads/")
            continue
        if not line:
            if current_branch == branch and current_path is not None:
                return current_path.resolve()
            current_path = None
            current_branch = None
    if current_branch == branch and current_path is not None:
        return current_path.resolve()
    return None


def _branch_exists(repository_root: Path, branch: str) -> bool:
    result = _git(
        repository_root,
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        check=False,
    )
    return result.returncode == 0


def read_existing_worktree_issue_file(
    *,
    worktree_config: WorktreeConfig,
    repository_root: Path,
    issue_file: Path,
    issue_heading: str,
) -> str | None:
    if worktree_config.root_dir is None:
        return None
    try:
        relative_issue_file = issue_file.resolve().relative_to(
            repository_root.resolve()
        )
    except ValueError:
        return None

    branch = slugify_issue(issue_heading)
    worktree_issue_file = (
        worktree_config.root_dir.resolve() / branch / relative_issue_file
    )
    try:
        return worktree_issue_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    except OSError:
        return None

    if not _branch_exists(repository_root, branch):
        return None
    result = _git(
        repository_root,
        ["show", f"{branch}:{relative_issue_file.as_posix()}"],
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def prepare_worktree_execution(
    *,
    worktree_config: WorktreeConfig,
    original_cwd: Path,
    repository_root: Path,
    issue_heading: str,
    base_ref: str,
) -> WorktreeExecution:
    if worktree_config.root_dir is None:
        resolved_cwd = original_cwd.resolve()
        return WorktreeExecution(
            enabled=False,
            original_cwd=resolved_cwd,
            execution_cwd=resolved_cwd,
            repository_root=repository_root.resolve(),
            worktree_path=None,
            branch=None,
            cleanup=False,
            created=False,
        )

    root_dir = worktree_config.root_dir.resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    branch = slugify_issue(issue_heading)
    worktree_path = (root_dir / branch).resolve()
    existing_branch_path = _worktree_branch_path(repository_root, branch)

    if worktree_path.exists() and existing_branch_path not in {None, worktree_path}:
        die(
            f"worktree branch {branch!r} already attached at {existing_branch_path}",
            classification="invalid_config",
        )

    created = False
    if existing_branch_path == worktree_path and worktree_path.exists():
        pass
    elif existing_branch_path is not None:
        die(
            f"worktree branch {branch!r} already attached at {existing_branch_path}",
            classification="invalid_config",
        )
    elif worktree_path.exists():
        die(
            "worktree path already exists without matching git worktree: "
            f"{worktree_path}",
            classification="invalid_config",
        )
    else:
        add_args = ["worktree", "add"]
        if _branch_exists(repository_root, branch):
            add_args.extend([str(worktree_path), branch])
        else:
            add_args.extend(["-b", branch, str(worktree_path), base_ref])
        try:
            _git(repository_root, add_args, check=True)
        except subprocess.CalledProcessError as error:
            stderr = error.stderr.strip() or error.stdout.strip() or str(error)
            die(
                f"failed to create git worktree at {worktree_path}: {stderr}",
                classification="invalid_config",
            )
        created = True

    return WorktreeExecution(
        enabled=True,
        original_cwd=original_cwd.resolve(),
        execution_cwd=worktree_path,
        repository_root=repository_root.resolve(),
        worktree_path=worktree_path,
        branch=branch,
        cleanup=worktree_config.cleanup,
        created=created,
    )


def cleanup_worktree_execution(execution: WorktreeExecution) -> None:
    if (
        not execution.enabled
        or not execution.cleanup
        or execution.worktree_path is None
    ):
        return
    status = _git(
        execution.repository_root,
        ["status", "--porcelain"],
        check=True,
        cwd=execution.execution_cwd,
    )
    if status.stdout.strip():
        return
    try:
        _git(
            execution.repository_root,
            ["worktree", "remove", str(execution.worktree_path)],
            check=True,
        )
    except subprocess.CalledProcessError:
        return


@contextmanager
def pushd(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(previous)
