from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib import error, parse, request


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
        raise ValueError(
            "JIRA auth requires bearer token or JIRA email plus API token"
        )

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

    @property
    def identity(self) -> str:
        return f"jira:{_normalize_base_url(self.base_url)}:{self.key}"


class JiraTransport(Protocol):
    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, object] | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> object: ...


class UrlLibJiraTransport:
    def __init__(self, *, base_url: str, auth: JiraAuth) -> None:
        self._base_url = _normalize_base_url(base_url)
        self._headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            **auth.headers(),
        }

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, object] | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> object:
        url = self._build_url(path, query)
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = request.Request(url, data=data, method=method, headers=self._headers)
        try:
            with request.urlopen(req) as response:
                raw = response.read().decode("utf-8")
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise JiraTransportError(
                "JIRA request failed",
                method=method,
                url=url,
                status_code=exc.code,
                body=body,
            ) from exc
        except error.URLError as exc:
            raise JiraTransportError(
                f"JIRA request failed: {exc.reason}",
                method=method,
                url=url,
            ) from exc
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise JiraTransportError(
                "JIRA response was not valid JSON",
                method=method,
                url=url,
                body=raw,
            ) from exc

    def _build_url(self, path: str, query: Mapping[str, object] | None) -> str:
        url = f"{self._base_url}/{path.lstrip('/')}"
        if not query:
            return url
        params: list[tuple[str, str]] = []
        for key, value in query.items():
            if value is None:
                continue
            params.append((key, str(value)))
        encoded = parse.urlencode(params)
        return f"{url}?{encoded}" if encoded else url


class JiraIssueProvider:
    def __init__(self, config: JiraProviderConfig, *, transport: JiraTransport) -> None:
        self._config = config
        self._transport = transport

    def fetch_issues(self) -> tuple[JiraIssue, ...]:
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

    def claim_issue(self, issue: JiraIssue) -> None:
        current = self.get_issue(issue.key)
        self._ensure_available_for_claim(current)
        self._update_labels(issue.key, [{"add": self._config.claim_label}])

    def complete_issue(self, issue: JiraIssue) -> None:
        current = self.get_issue(issue.key)
        label_ops: list[dict[str, str]] = []
        if self._config.claim_label in current.labels:
            label_ops.append({"remove": self._config.claim_label})
        if self._config.done_label not in current.labels:
            label_ops.append({"add": self._config.done_label})
        if not label_ops:
            return
        self._update_labels(issue.key, label_ops)

    def get_issue(self, key: str) -> JiraIssue:
        payload = self._transport.request_json(
            "GET",
            f"rest/api/2/issue/{key}",
            query={"fields": "summary,description,status,priority,labels"},
        )
        if not isinstance(payload, Mapping):
            raise JiraTransportError(
                "JIRA issue response was not an object",
                method="GET",
                url=f"{self._config.normalized_base_url}/rest/api/2/issue/{key}",
            )
        return self._issue_from_api(payload)

    def materialize_issue(self, issue: JiraIssue) -> str:
        description = render_jira_description(issue.description)
        acceptance = extract_acceptance_criteria(description)
        if not acceptance:
            acceptance = (
                "- [ ] Define acceptance criteria locally before implementation.",
            )
        labels = ", ".join(f"`{label}`" for label in issue.labels) or "none"
        priority = issue.priority or "Unspecified"
        description_block = description or "No description provided."
        acceptance_block = "\n".join(f"  {line}" for line in acceptance)
        return "\n".join(
            [
                f"# Issue {issue.key}: {issue.summary}",
                "",
                f"- **Status**: {issue.status}",
                f"- **Priority**: {priority}",
                f"- **URL**: {issue.url}",
                f"- **Labels**: {labels}",
                "- **Description**:",
                "",
                description_block,
                "",
                "- **Action plan**:",
                "- **Results**:",
                "- **Acceptance criteria**:",
                acceptance_block,
                "",
            ]
        )

    def _search_page(self, *, start_at: int) -> Mapping[str, object]:
        query = {
            "jql": self._config.jql,
            "startAt": start_at,
            "maxResults": self._config.page_size,
            "fields": "summary,description,status,priority,labels",
        }
        last_error: JiraTransportError | None = None
        for path in ("rest/api/3/search", "rest/api/2/search"):
            try:
                payload = self._transport.request_json("GET", path, query=query)
            except JiraTransportError as exc:
                if exc.status_code == 404:
                    last_error = exc
                    continue
                raise
            if not isinstance(payload, Mapping):
                raise JiraTransportError(
                    "JIRA search response was not an object",
                    method="GET",
                    url=f"{self._config.normalized_base_url}/{path}",
                )
            return payload
        assert last_error is not None
        raise last_error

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
            raise JiraTransportError(
                "JIRA issue is no longer claimable",
                method="GET",
                url=issue.url,
            )
        missing = set(self._config.required_labels) - labels
        if missing:
            raise JiraTransportError(
                "JIRA issue is missing required labels",
                method="GET",
                url=issue.url,
            )

    def _update_labels(self, key: str, label_ops: Sequence[Mapping[str, str]]) -> None:
        self._transport.request_json(
            "PUT",
            f"rest/api/2/issue/{key}",
            payload={"update": {"labels": list(label_ops)}},
        )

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
        labels = tuple(
            label
            for label in labels_value
            if isinstance(label, str)
        ) if isinstance(labels_value, list) else ()
        status = _nested_string(fields, "status", "name") or "Unknown"
        priority = _nested_string(fields, "priority", "name")
        return JiraIssue(
            base_url=self._config.normalized_base_url,
            key=key,
            summary=_require_string(fields, "summary"),
            url=f"{self._config.normalized_base_url}/browse/{key}",
            status=status,
            priority=priority,
            labels=labels,
            description=fields.get("description"),
        )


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
            "\n".join(f"> {line}" for line in block.splitlines())
            for block in blocks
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
