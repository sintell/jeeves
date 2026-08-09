from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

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
class GitHubIssue:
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


class SupportsGitHubJsonClient(Protocol):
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


class SupportsGitHubPullRequestClient(Protocol):
    def post_json(
        self,
        *path_segments: str,
        body: Any | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse: ...


class GitHubIssueProvider:
    def __init__(
        self,
        config: IssueSourceConfig,
        *,
        client: SupportsGitHubJsonClient | None = None,
        transport: SupportsGitHubJsonClient | None = None,
        workfile_root: Path | None = None,
    ) -> None:
        if config.github is None:
            raise ValueError("GitHub provider config is required")
        self._config = config.github
        self._repo = config.github.repo
        self._token = os.environ.get(config.github.token_env)
        self._client = (
            client
            or transport
            or ProviderHttpClient(
                base_url=config.github.api_base_url,
                default_headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "jeeves",
                },
            )
        )
        self._workfile_root = (
            workfile_root.resolve()
            if workfile_root is not None
            else (Path.cwd() / ".jeeves" / "github-issues").resolve()
        )

    def list_open_issues(self) -> tuple[GitHubIssue, ...]:
        issues: list[GitHubIssue] = []
        page = 1
        while True:
            payload = self._request_data(
                self._client.get_json(
                    "repos",
                    self._repo,
                    "issues",
                    query={
                        "state": "open",
                        "per_page": 100,
                        "page": page,
                        "labels": ",".join(self._config.eligibility_labels),
                    },
                    bearer_token=self._token,
                    require_auth=True,
                )
            )
            if not isinstance(payload, list):
                raise IssueLifecycleError(
                    classification="github_invalid_response",
                    message="GitHub issues API returned non-list payload",
                )
            for raw_issue in payload:
                issue = self._parse_issue(raw_issue)
                if issue is not None:
                    issues.append(issue)
            if len(payload) < 100:
                break
            page += 1
        return tuple(issues)

    def issue_file(self, issue: GitHubIssue) -> Path:
        owner, repo = self._repo.split("/", 1)
        return self._workfile_root / owner / repo / f"{issue.number}.md"

    def materialized_issue_text(self, issue: GitHubIssue) -> str:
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
            "- **Source**: GitHub",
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
                classification="github_issue_unavailable",
                message=(
                    f"GitHub issue {issue.display_ref} is no longer eligible to claim"
                ),
            )
        self._request_data(
            self._client.post_json(
                "repos",
                self._repo,
                "issues",
                str(issue.number),
                "labels",
                body={"labels": [self._config.claim_label]},
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def complete(self, issue_ref: IssueProviderRef) -> None:
        issue = self._fetch_issue(issue_ref)
        self._request_data(
            self._client.post_json(
                "repos",
                self._repo,
                "issues",
                str(issue.number),
                "labels",
                body={"labels": [self._config.done_label]},
                bearer_token=self._token,
                require_auth=True,
            )
        )
        if self._config.claim_label not in issue.labels:
            return
        self._request_data(
            self._client.delete_json(
                "repos",
                self._repo,
                "issues",
                str(issue.number),
                "labels",
                self._config.claim_label,
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def get_issue(self, issue_ref: IssueProviderRef) -> GitHubIssue:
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
                self._repo,
                "issues",
                str(issue.number),
                "comments",
                body={"body": render_completion_publication(publication)},
                bearer_token=self._token,
                require_auth=True,
            )
        )

    def _fetch_issue(self, issue_ref: IssueProviderRef) -> GitHubIssue:
        if (
            issue_ref.provider_name != "github"
            or issue_ref.provider_source != self._repo
        ):
            raise IssueLifecycleError(
                classification="github_issue_invalid",
                message="GitHub issue identity does not match configured repository",
            )
        payload = self._request_data(
            self._client.get_json(
                "repos",
                self._repo,
                "issues",
                issue_ref.native_issue_id,
                bearer_token=self._token,
                require_auth=True,
            )
        )
        if not isinstance(payload, dict):
            raise IssueLifecycleError(
                classification="github_invalid_response",
                message="GitHub issue API returned non-object payload",
            )
        issue = self._parse_issue(payload, require_eligibility=False)
        if issue is None:
            raise IssueUnavailableError(
                classification="github_issue_unavailable",
                message=f"GitHub issue {issue_ref.display_ref} is not claimable",
            )
        return issue

    def _parse_issue(
        self, payload: object, *, require_eligibility: bool = True
    ) -> GitHubIssue | None:
        if not isinstance(payload, dict):
            return None
        if "pull_request" in payload:
            return None
        number = payload.get("number")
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
        issue_ref = IssueProviderRef(
            provider_name="github",
            provider_source=self._repo,
            native_issue_id=str(number),
            stable_key=f"{self._repo}#{number}",
            display_ref=f"{self._repo}#{number}",
        )
        issue = GitHubIssue(
            number=number,
            title=title,
            url=html_url,
            state=state,
            body=body or "",
            labels=labels,
            display_ref=issue_ref.display_ref,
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

    def _request_data(self, response: JsonResponse) -> Any | None:
        return response.data

    def _has_completion_comment(self, issue_number: int, marker: str) -> bool:
        page = 1
        while True:
            payload = self._request_data(
                self._client.get_json(
                    "repos",
                    self._repo,
                    "issues",
                    str(issue_number),
                    "comments",
                    query={"per_page": 100, "page": page},
                    bearer_token=self._token,
                    require_auth=True,
                )
            )
            if not isinstance(payload, list):
                raise IssueLifecycleError(
                    classification="github_invalid_response",
                    message="GitHub comments API returned non-list payload",
                )
            if any(
                self._comment_body(comment).find(marker) >= 0
                for comment in payload
            ):
                return True
            if len(payload) < 100:
                return False
            page += 1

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


class GitHubPullRequestProvider:
    def __init__(
        self,
        config: PullRequestProviderConfig,
        *,
        client: SupportsGitHubPullRequestClient | None = None,
        transport: SupportsGitHubPullRequestClient | None = None,
    ) -> None:
        if config.kind != "github" or config.repo is None:
            raise ValueError("GitHub pull request provider config is required")
        self._config = config
        self._repo = config.repo
        self._repo_owner, self._repo_name = self._repo.split("/", 1)
        self._token = os.environ.get(config.token_env or "GITHUB_TOKEN")
        self._client = (
            client
            or transport
            or ProviderHttpClient(
                base_url=config.api_base_url or "https://api.github.com",
                default_headers={
                    "Accept": "application/vnd.github+json",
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
                classification="github_invalid_response",
                message="GitHub pull request API returned non-object payload",
            )
        number = payload.get("number")
        url = payload.get("html_url")
        if not isinstance(number, int) or not isinstance(url, str) or not url:
            raise PullRequestProviderError(
                classification="github_invalid_response",
                message="GitHub pull request API response is missing PR number or URL",
            )
        return PullRequestCreateResult(
            number=number,
            url=url,
            base_branch=self._config.base_branch,
            head_branch=request.head_branch,
        )


def github_provider_error_message(error: ProviderHttpError) -> str:
    status = "" if error.status_code is None else f" HTTP {error.status_code}"
    return f"GitHub provider request failed{status}: {error.message}"
