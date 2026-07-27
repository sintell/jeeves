from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

LOCAL_ISSUE_PROVIDER = "local"


@dataclass(frozen=True)
class IssueWorkContext:
    provider_type: str
    source_display_ref: str
    editable_workfile: Path
    source_issue_file: Path | None = None

    @property
    def is_local_provider(self) -> bool:
        return self.provider_type == LOCAL_ISSUE_PROVIDER


def local_issue_work_context(issue_file: Path) -> IssueWorkContext:
    resolved_issue_file = issue_file.resolve()
    return IssueWorkContext(
        provider_type=LOCAL_ISSUE_PROVIDER,
        source_display_ref=str(issue_file),
        editable_workfile=resolved_issue_file,
        source_issue_file=resolved_issue_file,
    )
