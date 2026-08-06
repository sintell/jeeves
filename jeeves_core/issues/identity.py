from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class IssueProviderRef:
    provider_name: str
    provider_source: str
    native_issue_id: str
    stable_key: str
    display_ref: str


def issue_provider_ref_to_dict(issue_ref: IssueProviderRef) -> dict[str, str]:
    return {
        "provider_name": issue_ref.provider_name,
        "provider_source": issue_ref.provider_source,
        "native_issue_id": issue_ref.native_issue_id,
        "stable_key": issue_ref.stable_key,
        "display_ref": issue_ref.display_ref,
    }


def issue_provider_ref_from_mapping(value: object) -> IssueProviderRef | None:
    if not isinstance(value, dict):
        return None
    provider_name = value.get("provider_name")
    provider_source = value.get("provider_source")
    native_issue_id = value.get("native_issue_id")
    stable_key = value.get("stable_key")
    display_ref = value.get("display_ref")
    if not all(
        isinstance(item, str) and item
        for item in (
            provider_name,
            provider_source,
            native_issue_id,
            stable_key,
            display_ref,
        )
    ):
        return None
    return IssueProviderRef(
        provider_name=str(provider_name),
        provider_source=str(provider_source),
        native_issue_id=str(native_issue_id),
        stable_key=str(stable_key),
        display_ref=str(display_ref),
    )


def issue_provider_ref_json(value: object) -> dict[str, Any] | None:
    issue_ref = issue_provider_ref_from_mapping(value)
    if issue_ref is None:
        return None
    return issue_provider_ref_to_dict(issue_ref)


def local_issue_provider_ref(issue_file: Path, issue_heading: str) -> IssueProviderRef:
    provider_source = normalized_issue_file(issue_file)
    heading_anchor = (
        issue_heading.lstrip("# ").split(":", 1)[0].strip().replace(" ", "-")
    )
    return IssueProviderRef(
        provider_name="local",
        provider_source=provider_source,
        native_issue_id=issue_heading,
        stable_key=f"{provider_source}#{issue_heading}",
        display_ref=f"{issue_file.name}#{heading_anchor}",
    )


def normalized_issue_file(issue_file: Path) -> str:
    return str(issue_file.resolve())


def issue_identity_key(
    issue_file: Path | None = None,
    issue_title: str | None = None,
    *,
    original_issue_file: Path | None = None,
    issue_ref: IssueProviderRef | None = None,
) -> str:
    if issue_ref is not None:
        identity_value = "\0".join(
            (
                issue_ref.provider_name,
                issue_ref.provider_source,
                issue_ref.native_issue_id,
                issue_ref.stable_key,
            )
        )
        return hashlib.sha256(identity_value.encode("utf-8")).hexdigest()
    if issue_file is None or issue_title is None:
        raise TypeError("issue_file and issue_title are required for local identity")
    identity_file = original_issue_file or issue_file
    return hashlib.sha256(
        f"{normalized_issue_file(identity_file)}\0{issue_title}".encode("utf-8")
    ).hexdigest()
