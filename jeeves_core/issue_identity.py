from __future__ import annotations

import hashlib
from pathlib import Path


def normalized_issue_file(issue_file: Path) -> str:
    return str(issue_file.resolve())


def issue_identity_key(
    issue_file: Path,
    issue_title: str,
    *,
    original_issue_file: Path | None = None,
) -> str:
    identity_file = original_issue_file or issue_file
    return hashlib.sha256(
        f"{normalized_issue_file(identity_file)}\0{issue_title}".encode("utf-8")
    ).hexdigest()
