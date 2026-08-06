from __future__ import annotations

import base64
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib import parse

from jeeves_core.core.config import IssueSourceConfig, JiraIssueSourceConfig
from jeeves_core.issues.identity import IssueProviderRef
from jeeves_core.issues.models import (
    CompletionPublication,
    IssueLifecycleError,
)
from jeeves_core.issues.results import render_completion_publication
from jeeves_core.providers.http import (
    JsonResponse,
    ProviderHttpClient,
    ProviderHttpError,
)

SYNTHETIC_ACCEPTANCE_CRITERION = (
    "Define acceptance criteria locally before implementation."
)


def _normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/")


class JiraTransportError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        method: str,
        url: str,
        status_code: int | None = None,
        body: str | None = None,
    ) -> None:
        details = [message, f"{method} {url}"]
        if status_code is not None:
            details.append(f"status {status_code}")
        super().__init__(": ".join(details))
        self.method = method
        self.url = url
        self.status_code = status_code
        self.body = body


@dataclass(frozen=True)
class IssueUnavailableError(IssueLifecycleError):
    pass


@dataclass(frozen=True)
class JiraAuth:
    bearer_token: str | None = None
    email: str | None = None
    api_token: str | None = None

    @classmethod
    def from_env(
        cls,
        *,
        bearer_token_env: str = "JIRA_BEARER_TOKEN",
        email_env: str = "JIRA_EMAIL",
        api_token_env: str = "JIRA_API_TOKEN",
    ) -> JiraAuth:
        bearer_token = os.getenv(bearer_token_env)
        email = os.getenv(email_env)
        api_token = os.getenv(api_token_env)
        auth = cls(
            bearer_token=bearer_token or None,
            email=email or None,
            api_token=api_token or None,
        )
        auth.validate()
        return auth

    def validate(self) -> None:
        if self.bearer_token:
            return
        if self.email and self.api_token:
            return
        raise ValueError("JIRA auth requires bearer token or JIRA email plus API token")

    def headers(self) -> dict[str, str]:
        self.validate()
        if self.bearer_token:
            return {"Authorization": f"Bearer {self.bearer_token}"}
        raw = f"{self.email}:{self.api_token}".encode("utf-8")
        encoded = base64.b64encode(raw).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}


@dataclass(frozen=True)
class JiraProviderConfig:
    base_url: str
    jql: str
    required_labels: tuple[str, ...] = ()
    claim_label: str = "jeeves-in-progress"
    done_label: str = "jeeves-done"
    page_size: int = 50

    def __post_init__(self) -> None:
        if not self.base_url.strip():
            raise ValueError("JIRA base URL is required")
        if not self.jql.strip():
            raise ValueError("JIRA JQL is required")
        if self.page_size <= 0:
            raise ValueError("JIRA page size must be positive")

    @property
    def normalized_base_url(self) -> str:
        return _normalize_base_url(self.base_url)

    @classmethod
    def from_source_config(cls, config: JiraIssueSourceConfig) -> JiraProviderConfig:
        return cls(
            base_url=config.base_url,
            jql=config.jql,
            required_labels=config.eligibility_labels,
            claim_label=config.claim_label,
            done_label=config.done_label,
        )


@dataclass(frozen=True)
class JiraIssue:
    base_url: str
    key: str
    summary: str
    url: str
    status: str
    priority: str | None
    labels: tuple[str, ...]
    description: object | None
    display_ref: str
    issue_ref: IssueProviderRef

    @property
    def identity(self) -> str:
        return f"jira:{_normalize_base_url(self.base_url)}:{self.key}"


class JiraTransport(Protocol):
    def get_json(
        self,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...

    def put_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...


class JiraIssueProvider:
    def __init__(
        self,
        config: IssueSourceConfig | JiraProviderConfig,
        *,
        client: JiraTransport | None = None,
        transport: JiraTransport | None = None,
        auth: JiraAuth | None = None,
        workfile_root: Path | None = None,
    ) -> None:
        if isinstance(config, IssueSourceConfig):
            if config.jira is None:
                raise ValueError("JIRA provider config is required")
            source_config = config.jira
            self._config = JiraProviderConfig.from_source_config(source_config)
            self._auth = auth or JiraAuth.from_env(
                bearer_token_env=source_config.bearer_token_env,
                email_env=source_config.username_env,
                api_token_env=source_config.token_env,
            )
        else:
            self._config = config
            self._auth = auth or JiraAuth.from_env()
        self._client = (
            client
            or transport
            or ProviderHttpClient(
                base_url=self._config.normalized_base_url,
                default_headers={"User-Agent": "jeeves"},
            )
        )
        self._workfile_root = (
            workfile_root.resolve()
            if workfile_root is not None
            else (Path.cwd() / ".jeeves" / "jira-issues").resolve()
        )

    def list_open_issues(self) -> tuple[JiraIssue, ...]:
        issues: list[JiraIssue] = []
        start_at = 0
        while True:
            payload = self._search_page(start_at=start_at)
            raw_issues = payload.get("issues")
            if not isinstance(raw_issues, list):
                raise JiraTransportError(
                    "JIRA search response missing issues list",
                    method="GET",
                    url=self._config.normalized_base_url,
                )
            page = [self._issue_from_api(raw_issue) for raw_issue in raw_issues]
            issues.extend(issue for issue in page if self._is_eligible(issue))

            page_count = len(raw_issues)
            total = payload.get("total")
            if not isinstance(total, int) or page_count == 0:
                break
            start_at += page_count
            if start_at >= total:
                break
        return tuple(issues)

    def issue_file(self, issue: JiraIssue) -> Path:
        site = _safe_path_component(
            parse.urlsplit(issue.base_url).netloc or issue.base_url
        )
        return self._workfile_root / site / f"{issue.key}.md"

    def materialized_issue_text(self, issue: JiraIssue) -> str:
        description = render_jira_description(issue.description)
        acceptance = extract_acceptance_criteria(description)
        if not acceptance:
            acceptance = (f"- [ ] {SYNTHETIC_ACCEPTANCE_CRITERION}",)
        labels = ", ".join(issue.labels) if issue.labels else "none"
        priority = issue.priority or "Unspecified"
        description_block = description or "No description provided."
        lines = [
            f"# Issue {issue.key}: {issue.summary}",
            "",
            f"- **Status**: {issue.status}",
            "- **Source**: JIRA",
            f"- **Source ref**: {issue.key}",
            f"- **URL**: {issue.url}",
            f"- **Priority**: {priority}",
            f"- **Labels**: {labels}",
            "- **Action plan**:",
            "- **Results**:",
            "- **Acceptance criteria**:",
        ]
        lines.extend(f"  {line}" for line in acceptance)
        lines.extend(["", "## Source issue description", "", description_block])
        return "\n".join(lines).rstrip() + "\n"

    def claim(self, issue_ref: IssueProviderRef) -> None:
        issue = self._fetch_issue(issue_ref)
        self._ensure_available_for_claim(issue)
        self._update_labels(issue.key, [{"add": self._config.claim_label}])

    def complete(self, issue_ref: IssueProviderRef) -> None:
        issue = self._fetch_issue(issue_ref)
        label_ops: list[dict[str, str]] = []
        if self._config.claim_label in issue.labels:
            label_ops.append({"remove": self._config.claim_label})
        if self._config.done_label not in issue.labels:
            label_ops.append({"add": self._config.done_label})
        if not label_ops:
            return
        self._update_labels(issue.key, label_ops)

    def fetch_issues(self) -> tuple[JiraIssue, ...]:
        return self.list_open_issues()

    def claim_issue(self, issue: JiraIssue) -> None:
        self.claim(issue.issue_ref)

    def complete_issue(self, issue: JiraIssue) -> None:
        self.complete(issue.issue_ref)

    def materialize_issue(self, issue: JiraIssue) -> str:
        return self.materialized_issue_text(issue)

    def fetch_issue(self, issue_ref: IssueProviderRef) -> JiraIssue:
        return self._fetch_issue(issue_ref)

    def get_issue(self, key: str) -> JiraIssue:
        payload = self._request_data(
            self._client.get_json(
                "rest",
                "api",
                "2",
                "issue",
                key,
                query={"fields": "summary,description,status,priority,labels"},
                headers=self._auth.headers(),
            )
        )
        if not isinstance(payload, Mapping):
            raise JiraTransportError(
                "JIRA issue response was not an object",
                method="GET",
                url=f"{self._config.normalized_base_url}/rest/api/2/issue/{key}",
            )
        return self._issue_from_api(payload)

    def publish_result(
        self, issue_ref: IssueProviderRef, publication: CompletionPublication
    ) -> None:
        issue = self._fetch_issue(issue_ref)
        if self._has_completion_comment(issue.key, publication.marker):
            return
        self._request_data(
            self._client.post_json(
                "rest",
                "api",
                "2",
                "issue",
                issue.key,
                "comment",
                body={"body": render_completion_publication(publication)},
                headers=self._auth.headers(),
            )
        )

    def _fetch_issue(self, issue_ref: IssueProviderRef) -> JiraIssue:
        if (
            issue_ref.provider_name != "jira"
            or issue_ref.provider_source != self._config.normalized_base_url
        ):
            raise IssueLifecycleError(
                classification="jira_issue_invalid",
                message="JIRA issue identity does not match configured site",
            )
        return self.get_issue(issue_ref.native_issue_id)

    def _search_page(self, *, start_at: int) -> Mapping[str, object]:
        query = {
            "jql": self._config.jql,
            "startAt": start_at,
            "maxResults": self._config.page_size,
            "fields": "summary,description,status,priority,labels",
        }
        last_error: JiraTransportError | None = None
        last_http_error: ProviderHttpError | None = None
        for path in ("rest/api/3/search", "rest/api/2/search"):
            try:
                payload = self._request_data(
                    self._client.get_json(
                        *path.split("/"),
                        query=query,
                        headers=self._auth.headers(),
                    )
                )
            except JiraTransportError as exc:
                if exc.status_code == 404:
                    last_error = exc
                    continue
                raise
            except ProviderHttpError as exc:
                if exc.status_code == 404:
                    last_http_error = exc
                    continue
                raise
            if not isinstance(payload, Mapping):
                raise JiraTransportError(
                    "JIRA search response was not an object",
                    method="GET",
                    url=f"{self._config.normalized_base_url}/{path}",
                )
            return payload
        if last_error is not None:
            raise last_error
        assert last_http_error is not None
        raise last_http_error

    def _is_eligible(self, issue: JiraIssue) -> bool:
        labels = set(issue.labels)
        required = set(self._config.required_labels)
        if not required.issubset(labels):
            return False
        return (
            self._config.claim_label not in labels
            and self._config.done_label not in labels
        )

    def _ensure_available_for_claim(self, issue: JiraIssue) -> None:
        labels = set(issue.labels)
        if self._config.claim_label in labels or self._config.done_label in labels:
            raise IssueUnavailableError(
                classification="jira_issue_unavailable",
                message=f"JIRA issue {issue.key} is no longer eligible to claim",
            )
        missing = set(self._config.required_labels) - labels
        if missing:
            raise IssueUnavailableError(
                classification="jira_issue_unavailable",
                message=f"JIRA issue {issue.key} is missing required labels",
            )

    def _update_labels(self, key: str, label_ops: Sequence[Mapping[str, str]]) -> None:
        self._request_data(
            self._client.put_json(
                "rest",
                "api",
                "2",
                "issue",
                key,
                body={"update": {"labels": list(label_ops)}},
                headers=self._auth.headers(),
            )
        )

    def _has_completion_comment(self, issue_key: str, marker: str) -> bool:
        start_at = 0
        while True:
            payload = self._request_data(
                self._client.get_json(
                    "rest",
                    "api",
                    "2",
                    "issue",
                    issue_key,
                    "comment",
                    query={"startAt": start_at, "maxResults": self._config.page_size},
                    headers=self._auth.headers(),
                )
            )
            if not isinstance(payload, Mapping):
                raise JiraTransportError(
                    "JIRA comments response was not an object",
                    method="GET",
                    url=(
                        f"{self._config.normalized_base_url}/rest/api/2/issue/"
                        f"{issue_key}/comment"
                    ),
                )
            comments = payload.get("comments")
            if not isinstance(comments, list):
                raise JiraTransportError(
                    "JIRA comments response missing comments list",
                    method="GET",
                    url=(
                        f"{self._config.normalized_base_url}/rest/api/2/issue/"
                        f"{issue_key}/comment"
                    ),
                )
            if any(marker in self._comment_body(comment) for comment in comments):
                return True
            page_count = len(comments)
            total = payload.get("total")
            if not isinstance(total, int) or page_count == 0:
                return False
            start_at += page_count
            if start_at >= total:
                return False

    def _request_data(self, response: JsonResponse) -> object | None:
        return response.data

    def _comment_body(self, payload: object) -> str:
        if not isinstance(payload, Mapping):
            return ""
        body = payload.get("body")
        return body if isinstance(body, str) else ""

    def _issue_from_api(self, raw_issue: object) -> JiraIssue:
        if not isinstance(raw_issue, Mapping):
            raise JiraTransportError(
                "JIRA issue payload was not an object",
                method="GET",
                url=self._config.normalized_base_url,
            )
        key = _require_string(raw_issue, "key")
        fields = raw_issue.get("fields")
        if not isinstance(fields, Mapping):
            raise JiraTransportError(
                "JIRA issue payload missing fields object",
                method="GET",
                url=f"{self._config.normalized_base_url}/browse/{key}",
            )
        labels_value = fields.get("labels")
        labels = (
            tuple(label for label in labels_value if isinstance(label, str))
            if isinstance(labels_value, list)
            else ()
        )
        status = _nested_string(fields, "status", "name") or "Unknown"
        priority = _nested_string(fields, "priority", "name")
        issue_ref = IssueProviderRef(
            provider_name="jira",
            provider_source=self._config.normalized_base_url,
            native_issue_id=key,
            stable_key=f"{self._config.normalized_base_url}#{key}",
            display_ref=key,
        )
        return JiraIssue(
            base_url=self._config.normalized_base_url,
            key=key,
            summary=_require_string(fields, "summary"),
            url=f"{self._config.normalized_base_url}/browse/{key}",
            status=status,
            priority=priority,
            labels=labels,
            description=fields.get("description"),
            display_ref=key,
            issue_ref=issue_ref,
        )


def jira_provider_error_message(error: ProviderHttpError) -> str:
    status = "" if error.status_code is None else f" HTTP {error.status_code}"
    return f"JIRA provider request failed{status}: {error.message}"


def _require_string(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise JiraTransportError(
            f"JIRA payload missing string field {key!r}",
            method="GET",
            url="payload",
        )
    return value


def _nested_string(mapping: Mapping[str, object], *path: str) -> str | None:
    current: object = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current if isinstance(current, str) and current.strip() else None


def _safe_path_component(value: str) -> str:
    safe = "".join(char if char.isalnum() or char in "._-" else "-" for char in value)
    return safe.strip("-._") or "jira"


def render_jira_description(description: object | None) -> str:
    if description is None:
        return ""
    if isinstance(description, str):
        return description.strip()
    if isinstance(description, Mapping):
        blocks = _render_adf_block(description, depth=0)
        return "\n\n".join(block for block in blocks if block.strip()).strip()
    return str(description).strip()


def _render_adf_block(node: Mapping[str, object], *, depth: int) -> list[str]:
    node_type = node.get("type")
    if node_type == "doc":
        return _render_children(node.get("content"), depth=depth)
    if node_type == "paragraph":
        text = _render_inline_children(node.get("content"))
        return [text] if text else []
    if node_type == "heading":
        level = node.get("attrs", {})
        heading_level = 2
        if isinstance(level, Mapping):
            raw_level = level.get("level")
            if isinstance(raw_level, int) and raw_level > 0:
                heading_level = min(raw_level, 6)
        text = _render_inline_children(node.get("content"))
        return [f"{'#' * heading_level} {text}".rstrip()] if text else []
    if node_type == "bulletList":
        return _render_list(node.get("content"), depth=depth, ordered=False)
    if node_type == "orderedList":
        return _render_list(node.get("content"), depth=depth, ordered=True)
    if node_type == "listItem":
        return _render_children(node.get("content"), depth=depth)
    if node_type == "taskList":
        return _render_task_list(node.get("content"), depth=depth)
    if node_type == "taskItem":
        return _render_task_item(node, depth=depth)
    if node_type == "codeBlock":
        text = _render_inline_children(node.get("content"))
        return ["```\n" + text + "\n```"] if text else []
    if node_type == "blockquote":
        blocks = _render_children(node.get("content"), depth=depth)
        return [
            "\n".join(f"> {line}" for line in block.splitlines()) for block in blocks
        ]
    text = _render_inline_children(node.get("content"))
    return [text] if text else []


def _render_children(content: object, *, depth: int) -> list[str]:
    if not isinstance(content, list):
        return []
    blocks: list[str] = []
    for child in content:
        if isinstance(child, Mapping):
            blocks.extend(_render_adf_block(child, depth=depth))
    return blocks


def _render_list(content: object, *, depth: int, ordered: bool) -> list[str]:
    if not isinstance(content, list):
        return []
    blocks: list[str] = []
    for index, item in enumerate(content, start=1):
        if not isinstance(item, Mapping):
            continue
        rendered = _render_adf_block(item, depth=depth + 1)
        if not rendered:
            continue
        prefix = f"{index}. " if ordered else "- "
        first, *rest = rendered
        lines = [prefix + first]
        indent = "   " if ordered else "  "
        for block in rest:
            lines.extend(f"{indent}{line}" for line in block.splitlines())
        blocks.append("\n".join(lines))
    return blocks


def _render_task_list(content: object, *, depth: int) -> list[str]:
    if not isinstance(content, list):
        return []
    blocks: list[str] = []
    for item in content:
        if not isinstance(item, Mapping):
            continue
        blocks.extend(_render_adf_block(item, depth=depth + 1))
    return blocks


def _render_task_item(node: Mapping[str, object], *, depth: int) -> list[str]:
    rendered = _render_children(node.get("content"), depth=depth)
    attrs = node.get("attrs")
    state = attrs.get("state") if isinstance(attrs, Mapping) else None
    marker = "x" if state == "DONE" else " "
    if not rendered:
        return [f"- [{marker}]"]
    first, *rest = rendered
    lines = [f"- [{marker}] {first}"]
    for block in rest:
        lines.extend(f"  {line}" for line in block.splitlines())
    return ["\n".join(lines)]


def _render_inline_children(content: object) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for child in content:
        if not isinstance(child, Mapping):
            continue
        child_type = child.get("type")
        if child_type == "text":
            text = child.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif child_type == "hardBreak":
            parts.append("\n")
        else:
            parts.append(_render_inline_children(child.get("content")))
    return "".join(parts).strip()


def extract_acceptance_criteria(description: str) -> tuple[str, ...]:
    items = []
    for line in description.splitlines():
        stripped = line.strip()
        if stripped.startswith(("- [ ] ", "- [x] ", "- [X] ")):
            items.append(stripped)
    return tuple(items)
