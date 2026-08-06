from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

LOCAL_ISSUE_PROVIDER = "local"


@dataclass(frozen=True, init=False)
class IssueWorkContext:
    provider_type: str
    source_display_ref: str
    editable_workfile: Path
    workfile_path: Path
    source_display_label: str
    editable_file: Path
    source_issue_file: Path | None = None
    provider_ref: str | None = None
    selected_issue_text: str | None = None
    source_ref: object | None = None
    original_source_ref: object | None = None
    execution_issue_text: str | None = None
    mode: Literal["local", "remote"] = "local"

    def __init__(
        self,
        *,
        provider_type: str | None = None,
        source_display_ref: str | None = None,
        editable_workfile: Path | None = None,
        source_issue_file: Path | None = None,
        workfile_path: Path | None = None,
        provider_ref: str | None = None,
        source_display_label: str | None = None,
        selected_issue_text: str | None = None,
        editable_file: Path | None = None,
        source_ref: object | None = None,
        original_source_ref: object | None = None,
        execution_issue_text: str | None = None,
        mode: Literal["local", "remote"] = "local",
    ) -> None:
        resolved_workfile = editable_workfile or workfile_path or editable_file
        if resolved_workfile is None:
            raise TypeError("IssueWorkContext requires an editable workfile path")
        resolved_source_display = (
            source_display_ref
            or source_display_label
            or provider_ref
            or str(resolved_workfile)
        )
        resolved_provider_type = provider_type
        if resolved_provider_type is None:
            if provider_ref is not None and ":" in provider_ref:
                resolved_provider_type = provider_ref.split(":", 1)[0]
            elif mode == "remote":
                resolved_provider_type = "remote"
            else:
                resolved_provider_type = LOCAL_ISSUE_PROVIDER
        resolved_mode = mode
        if (
            mode == "local"
            and resolved_provider_type != LOCAL_ISSUE_PROVIDER
            and source_issue_file is None
        ):
            resolved_mode = "remote"
        object.__setattr__(self, "provider_type", resolved_provider_type)
        object.__setattr__(self, "source_display_ref", resolved_source_display)
        object.__setattr__(self, "editable_workfile", resolved_workfile)
        object.__setattr__(self, "source_issue_file", source_issue_file)
        object.__setattr__(self, "workfile_path", workfile_path or resolved_workfile)
        object.__setattr__(self, "provider_ref", provider_ref)
        object.__setattr__(self, "source_display_label", resolved_source_display)
        object.__setattr__(self, "selected_issue_text", selected_issue_text)
        object.__setattr__(self, "editable_file", editable_file or resolved_workfile)
        object.__setattr__(self, "source_ref", source_ref)
        object.__setattr__(self, "original_source_ref", original_source_ref)
        object.__setattr__(
            self,
            "execution_issue_text",
            execution_issue_text
            if execution_issue_text is not None
            else selected_issue_text,
        )
        object.__setattr__(self, "mode", resolved_mode)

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
        mode="local",
    )
