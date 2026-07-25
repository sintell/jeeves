from __future__ import annotations

import subprocess
from pathlib import Path


def resolve_git_commit(repository_root: Path, commit: str) -> str | None:
    candidate = commit.strip()
    if not candidate:
        return None

    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
        capture_output=True,
        check=False,
        cwd=repository_root,
        text=True,
    )
    if result.returncode != 0:
        return None
    resolved = result.stdout.strip()
    return resolved or None


def git_commit_exists(repository_root: Path, commit: str) -> bool:
    return resolve_git_commit(repository_root, commit) is not None
