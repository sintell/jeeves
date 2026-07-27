from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, cast


@dataclass(frozen=True)
class IssueIdentity:
    provider_name: str | None = None
    provider_source: str | None = None
    native_issue_id: str | None = None
    display_ref: str | None = None
    source_url: str | None = None

    @property
    def is_provider_backed(self) -> bool:
        return (
            self.provider_name is not None
            and self.provider_source is not None
            and self.native_issue_id is not None
        )


def issue_identity_from_mapping(entry: Mapping[str, object]) -> IssueIdentity | None:
    provider_name = entry.get("provider_name")
    provider_source = entry.get("provider_source")
    native_issue_id = entry.get("native_issue_id")
    display_ref = entry.get("display_ref")
    source_url = entry.get("source_url")
    identity = IssueIdentity(
        provider_name=provider_name if isinstance(provider_name, str) else None,
        provider_source=(provider_source if isinstance(provider_source, str) else None),
        native_issue_id=(native_issue_id if isinstance(native_issue_id, str) else None),
        display_ref=display_ref if isinstance(display_ref, str) else None,
        source_url=source_url if isinstance(source_url, str) else None,
    )
    return identity if identity.is_provider_backed else None


def normalized_issue_file(issue_file: Path) -> str:
    return str(issue_file.resolve())


def issue_identity_key(
    issue_file: Path | None = None,
    issue_title: str | None = None,
    *,
    original_issue_file: Path | None = None,
    identity: IssueIdentity | None = None,
) -> str:
    if identity is not None and identity.is_provider_backed:
        return hashlib.sha256(
            (
                f"{cast(str, identity.provider_name)}\0"
                f"{cast(str, identity.provider_source)}\0"
                f"{cast(str, identity.native_issue_id)}"
            ).encode("utf-8")
        ).hexdigest()
    if issue_file is None or issue_title is None:
        raise TypeError("issue_file and issue_title are required for local identity")
    identity_file = original_issue_file or issue_file
    return hashlib.sha256(
        f"{normalized_issue_file(identity_file)}\0{issue_title}".encode("utf-8")
    ).hexdigest()
