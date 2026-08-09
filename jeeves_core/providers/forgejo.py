from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from jeeves_core.core.config import IssueSourceConfig, PullRequestProviderConfig
from jeeves_core.issues.acceptance import AcceptanceCriterionItem
from jeeves_core.issues.identity import IssueProviderRef
from jeeves_core.issues.models import (
    CompletionPublication,
    IssueLifecycleError,
)
from jeeves_core.issues.parsing import parse_issue_text
from jeeves_core.issues.results import render_completion_publication
from jeeves_core.providers.http import (
    JsonResponse,
    ProviderHttpClient,
    ProviderHttpError,
)
from jeeves_core.providers.pull_requests import (
    PullRequestCreateRequest,
    PullRequestCreateResult,
    PullRequestProviderError,
)

SYNTHETIC_ACCEPTANCE_CRITERION = "Resolve issue described by source ticket."


@dataclass(frozen=True)
class ForgejoIssue:
    number: int
    title: str
    url: str
    state: str
    body: str
    labels: tuple[str, ...]
    display_ref: str
    issue_ref: IssueProviderRef


@dataclass(frozen=True)
class IssueUnavailableError(IssueLifecycleError):
    pass


class SupportsForgejoJsonClient(Protocol):
    def get_json(
        self,
        *path_segments: str,
        query: dict[str, object] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...

    def post_json(
        self,
        *path_segments: str,
        body: Any | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...

    def delete_json(
        self,
        *path_segments: str,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...


class SupportsForgejoPullRequestClient(Protocol):
    def post_json(
        self,
        *path_segments: str,
        body: Any | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...


class ForgejoIssueProvider:
    def __init__(
        self,
        config: IssueSourceConfig,
        *,
        client: SupportsForgejoJsonClient | None = None,
        transport: SupportsForgejoJsonClient | None = None,
        workfile_root: Path | None = None,
    ) -> None:
        if config.forgejo is None:
            raise ValueError("Forgejo provider config is required")
        self._config = config.forgejo
        self._repo = config.forgejo.repo
        self._repo_owner, self._repo_name = self._repo.split("/", 1)
        self._token = os.environ.get(config.forgejo.token_env)
        self._instance_url = _normalize_instance_url(config.forgejo.base_url)
        self._provider_source = _provider_source(self._instance_url, self._repo)
        self._display_source = _display_source(self._instance_url, self._repo)
        self._client = (
            client
            or transport
            or ProviderHttpClient(
                base_url=_api_base_url(self._instance_url),
                default_headers={
                    "Accept": "application/json",
                    "User-Agent": "jeeves",
                },
            )
        )
        self._workfile_root = (
            workfile_root.resolve()
            if workfile_root is not None
            else (Path.cwd() / ".jeeves" / "forgejo-issues").resolve()
        )
        self._label_ids: dict[str, int] | None = None

    def list_open_issues(self) -> tuple[ForgejoIssue, ...]:
        issues: list[ForgejoIssue] = []
        page = 1
        while True:
            response = self._client.get_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                query={
                    "state": "open",
                    "limit": 100,
                    "page": page,
                    "labels": ",".join(self._config.eligibility_labels),
                    "type": "issues",
                },
                bearer_token=self._token,
                require_auth=True,
            )
            payload = self._request_data(response)
            if not isinstance(payload, list):
                raise IssueLifecycleError(
                    classification="forgejo_invalid_response",
                    message="Forgejo issues API returned non-list payload",
                )
            for raw_issue in payload:
                issue = self._parse_issue(raw_issue)
                if issue is not None:
                    issues.append(issue)
            next_page = self._next_page(response)
            if next_page is not None:
                page = next_page
                continue
            if len(payload) < 100:
                break
            page += 1
        return tuple(issues)

    def issue_file(self, issue: ForgejoIssue) -> Path:
        return (
            self._workfile_root
            / Path(*_workfile_source_segments(self._instance_url))
            / self._repo_owner
            / self._repo_name
            / f"{issue.number}.md"
        )

    def materialized_issue_text(self, issue: ForgejoIssue) -> str:
        parsed = parse_issue_text(
            f"# Issue {issue.display_ref}: {issue.title}\n\n{issue.body}"
        )
        acceptance_items = parsed.acceptance_criteria_items or (
            AcceptanceCriterionItem(
                text=SYNTHETIC_ACCEPTANCE_CRITERION,
                checked=False,
            ),
        )
        labels = ", ".join(issue.labels) if issue.labels else "none"
        source_body = issue.body.strip() or "_No issue body provided._"
        lines = [
            f"# Issue {issue.display_ref}: {issue.title}",
            "",
            f"- **Status**: {issue.state.title()}",
            "- **Source**: Forgejo",
            f"- **Source ref**: {issue.display_ref}",
            f"- **URL**: {issue.url}",
            f"- **Labels**: {labels}",
            "- **Action plan**:",
            "- **Results**:",
            "- **Acceptance criteria**:",
        ]
        for item in acceptance_items:
            marker = "x" if item.checked else " "
            lines.append(f"  - [{marker}] {item.text}")
        lines.extend(["", "## Source issue body", "", source_body])
        return "\n".join(lines).rstrip() + "\n"

    def claim(self, issue_ref: IssueProviderRef) -> None:
        issue = self._fetch_issue(issue_ref)
        if not self._is_eligible(issue.labels):
            raise IssueUnavailableError(
                classification="forgejo_issue_unavailable",
                message=(
                    f"Forgejo issue {issue.display_ref} is no longer eligible to claim"
                ),
            )
        self._add_label(issue.number, self._config.claim_label)

    def complete(self, issue_ref: IssueProviderRef) -> None:
        issue = self._fetch_issue(issue_ref)
        self._add_label(issue.number, self._config.done_label)
        if self._config.claim_label not in issue.labels:
            return
        self._remove_label(issue.number, self._config.claim_label)

    def get_issue(self, issue_ref: IssueProviderRef) -> ForgejoIssue:
        return self._fetch_issue(issue_ref)

    def publish_result(
        self, issue_ref: IssueProviderRef, publication: CompletionPublication
    ) -> None:
        issue = self._fetch_issue(issue_ref)
        if self._has_completion_comment(issue.number, publication.marker):
            return
        self._request_data(
            self._client.post_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                str(issue.number),
                "comments",
                body={"body": render_completion_publication(publication)},
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def _fetch_issue(self, issue_ref: IssueProviderRef) -> ForgejoIssue:
        if (
            issue_ref.provider_name != "forgejo"
            or issue_ref.provider_source != self._provider_source
        ):
            raise IssueLifecycleError(
                classification="forgejo_issue_invalid",
                message="Forgejo issue identity does not match configured repository",
            )
        payload = self._request_data(
            self._client.get_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                issue_ref.native_issue_id,
                bearer_token=self._token,
                require_auth=True,
            )
        )
        if not isinstance(payload, dict):
            raise IssueLifecycleError(
                classification="forgejo_invalid_response",
                message="Forgejo issue API returned non-object payload",
            )
        issue = self._parse_issue(payload, require_eligibility=False)
        if issue is None:
            raise IssueUnavailableError(
                classification="forgejo_issue_unavailable",
                message=f"Forgejo issue {issue_ref.display_ref} is not claimable",
            )
        return issue

    def _parse_issue(
        self, payload: object, *, require_eligibility: bool = True
    ) -> ForgejoIssue | None:
        if not isinstance(payload, dict):
            return None
        if payload.get("pull_request") is not None:
            return None
        number = _issue_number(payload)
        title = payload.get("title")
        html_url = payload.get("html_url")
        state = payload.get("state")
        body = payload.get("body")
        raw_labels = payload.get("labels")
        if not (
            isinstance(number, int)
            and isinstance(title, str)
            and isinstance(html_url, str)
            and isinstance(state, str)
            and (isinstance(body, str) or body is None)
            and isinstance(raw_labels, list)
        ):
            return None
        labels = tuple(
            sorted(
                label_name
                for label_name in (
                    self._label_name(raw_label) for raw_label in raw_labels
                )
                if label_name is not None
            )
        )
        display_ref = f"{self._display_source}#{number}"
        issue_ref = IssueProviderRef(
            provider_name="forgejo",
            provider_source=self._provider_source,
            native_issue_id=str(number),
            stable_key=f"{self._provider_source}#{number}",
            display_ref=display_ref,
        )
        issue = ForgejoIssue(
            number=number,
            title=title,
            url=html_url,
            state=state,
            body=body or "",
            labels=labels,
            display_ref=display_ref,
            issue_ref=issue_ref,
        )
        if require_eligibility and not self._is_eligible(issue.labels):
            return None
        return issue

    def _is_eligible(self, labels: tuple[str, ...]) -> bool:
        label_set = set(labels)
        return (
            all(label in label_set for label in self._config.eligibility_labels)
            and self._config.claim_label not in label_set
            and self._config.done_label not in label_set
        )

    def _add_label(self, issue_number: int, label_name: str) -> None:
        label_id = self._label_id(label_name)
        self._request_data(
            self._client.post_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                str(issue_number),
                "labels",
                body={"labels": [label_id]},
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def _remove_label(self, issue_number: int, label_name: str) -> None:
        label_id = self._label_id(label_name)
        self._request_data(
            self._client.delete_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                str(issue_number),
                "labels",
                str(label_id),
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def _label_id(self, label_name: str) -> int:
        if self._label_ids is None:
            self._label_ids = self._fetch_label_ids()
        label_id = self._label_ids.get(label_name)
        if label_id is None:
            raise IssueLifecycleError(
                classification="forgejo_label_missing",
                message=f"Forgejo label not found in repository: {label_name}",
            )
        return label_id

    def _fetch_label_ids(self) -> dict[str, int]:
        label_ids: dict[str, int] = {}
        page = 1
        while True:
            response = self._client.get_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "labels",
                query={"limit": 100, "page": page},
                bearer_token=self._token,
                require_auth=True,
            )
            payload = self._request_data(response)
            if not isinstance(payload, list):
                raise IssueLifecycleError(
                    classification="forgejo_invalid_response",
                    message="Forgejo labels API returned non-list payload",
                )
            for raw_label in payload:
                if not isinstance(raw_label, dict):
                    continue
                label_name = raw_label.get("name")
                label_id = raw_label.get("id")
                if isinstance(label_name, str) and isinstance(label_id, int):
                    label_ids[label_name] = label_id
            next_page = self._next_page(response)
            if next_page is not None:
                page = next_page
                continue
            if len(payload) < 100:
                break
            page += 1
        return label_ids

    def _next_page(self, response: JsonResponse) -> int | None:
        value = response.headers.get("x-next-page")
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        try:
            next_page = int(value)
        except ValueError:
            return None
        return next_page if next_page > 0 else None

    def _request_data(self, response: JsonResponse) -> Any | None:
        return response.data

    def _has_completion_comment(self, issue_number: int, marker: str) -> bool:
        page = 1
        while True:
            response = self._client.get_json(
                "repos",
                self._repo_owner,
                self._repo_name,
                "issues",
                str(issue_number),
                "comments",
                query={"limit": 100, "page": page},
                bearer_token=self._token,
                require_auth=True,
            )
            payload = self._request_data(response)
            if not isinstance(payload, list):
                raise IssueLifecycleError(
                    classification="forgejo_invalid_response",
                    message="Forgejo comments API returned non-list payload",
                )
            if any(
                self._comment_body(comment).find(marker) >= 0
                for comment in payload
            ):
                return True
            next_page = self._next_page(response)
            if next_page is None and len(payload) < 100:
                return False
            page = next_page if next_page is not None else page + 1

    def _label_name(self, payload: object) -> str | None:
        if not isinstance(payload, dict):
            return None
        name = payload.get("name")
        return name if isinstance(name, str) else None

    def _comment_body(self, payload: object) -> str:
        if not isinstance(payload, dict):
            return ""
        body = payload.get("body")
        return body if isinstance(body, str) else ""


class ForgejoPullRequestProvider:
    def __init__(
        self,
        config: PullRequestProviderConfig,
        *,
        client: SupportsForgejoPullRequestClient | None = None,
        transport: SupportsForgejoPullRequestClient | None = None,
    ) -> None:
        if config.kind != "forgejo" or config.repo is None or config.base_url is None:
            raise ValueError("Forgejo pull request provider config is required")
        self._config = config
        self._repo = config.repo
        self._repo_owner, self._repo_name = self._repo.split("/", 1)
        self._token = os.environ.get(config.token_env or "FORGEJO_TOKEN")
        self._instance_url = _normalize_instance_url(config.base_url)
        self._client = (
            client
            or transport
            or ProviderHttpClient(
                base_url=_api_base_url(self._instance_url),
                default_headers={
                    "Accept": "application/json",
                    "User-Agent": "jeeves",
                },
            )
        )

    def create_pull_request(
        self, request: PullRequestCreateRequest
    ) -> PullRequestCreateResult:
        payload = self._client.post_json(
            "repos",
            self._repo_owner,
            self._repo_name,
            "pulls",
            body={
                "title": request.title,
                "body": request.body,
                "head": request.head_branch,
                "base": self._config.base_branch,
                "draft": request.draft,
            },
            bearer_token=self._token,
            require_auth=True,
        ).data
        if not isinstance(payload, dict):
            raise PullRequestProviderError(
                classification="forgejo_invalid_response",
                message="Forgejo pull request API returned non-object payload",
            )
        number = payload.get("number")
        if not isinstance(number, int):
            index = payload.get("index")
            number = index if isinstance(index, int) else None
        url = payload.get("html_url")
        if not isinstance(number, int) or not isinstance(url, str) or not url:
            raise PullRequestProviderError(
                classification="forgejo_invalid_response",
                message="Forgejo pull request API response is missing PR number or URL",
            )
        return PullRequestCreateResult(
            number=number,
            url=url,
            base_branch=self._config.base_branch,
            head_branch=request.head_branch,
        )


def forgejo_provider_error_message(error: ProviderHttpError) -> str:
    status = "" if error.status_code is None else f" HTTP {error.status_code}"
    return f"Forgejo provider request failed{status}: {error.message}"


def _api_base_url(base_url: str) -> str:
    return f"{base_url}/api/v1"


def _normalize_instance_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    normalized_path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, normalized_path, "", ""))


def _provider_source(base_url: str, repo: str) -> str:
    return f"{base_url}/{repo}"


def _display_source(base_url: str, repo: str) -> str:
    parsed = urlsplit(base_url)
    source = parsed.netloc
    if parsed.path and parsed.path != "/":
        source = f"{source}{parsed.path.rstrip('/')}"
    return f"{source}/{repo}"


def _workfile_source_segments(base_url: str) -> tuple[str, ...]:
    parsed = urlsplit(base_url)
    segments = [
        parsed.netloc,
        *(segment for segment in parsed.path.split("/") if segment),
    ]
    return tuple(segment for segment in segments if segment)


def _issue_number(payload: dict[str, object]) -> int | None:
    number = payload.get("number")
    if isinstance(number, int):
        return number
    index = payload.get("index")
    return index if isinstance(index, int) else None
