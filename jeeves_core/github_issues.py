from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from jeeves_core.config import IssueSourceConfig
from jeeves_core.issue_identity import IssueIdentity
from jeeves_core.transport import HttpTransport, TransportError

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
    identity: IssueIdentity


@dataclass
class IssueLifecycleError(Exception):
    classification: str
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass
class IssueUnavailableError(IssueLifecycleError):
    pass


class SupportsRequestJson(Protocol):
    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: object | None = None,
    ) -> object: ...


class GitHubIssueProvider:
    def __init__(
        self,
        config: IssueSourceConfig,
        *,
        transport: SupportsRequestJson | None = None,
        workfile_root: Path | None = None,
    ) -> None:
        if config.github_repo is None:
            raise ValueError("github_repo is required")
        self._config = config
        self._repo = config.github_repo
        self._transport = transport or HttpTransport(
            base_url=config.github_api_base_url,
            token=config.github_token(),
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
            payload = self._transport.request_json(
                "GET",
                f"/repos/{quote(self._repo, safe='')}/issues",
                query={
                    "state": "open",
                    "per_page": "100",
                    "page": str(page),
                    "labels": ",".join(self._config.github_labels),
                },
            )
            if not isinstance(payload, list):
                raise TransportError(
                    classification="issue_transport_error",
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
        from jeeves_core.issues import AcceptanceCriterionItem, parse_issue_text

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

    def claim(self, identity: IssueIdentity) -> None:
        issue = self._fetch_issue(identity)
        if not self._is_eligible(issue.labels):
            raise IssueUnavailableError(
                classification="github_issue_unavailable",
                message=(
                    f"GitHub issue {issue.display_ref} is no longer eligible to claim"
                ),
            )
        claim_label = self._config.github_claim_label
        if claim_label is None:
            return
        self._transport.request_json(
            "POST",
            f"/repos/{quote(self._repo, safe='')}/issues/{issue.number}/labels",
            payload={"labels": [claim_label]},
        )

    def complete(self, identity: IssueIdentity) -> None:
        issue = self._fetch_issue(identity)
        done_label = self._config.github_done_label
        if done_label is None:
            return
        self._transport.request_json(
            "POST",
            f"/repos/{quote(self._repo, safe='')}/issues/{issue.number}/labels",
            payload={"labels": [done_label]},
        )
        claim_label = self._config.github_claim_label
        if claim_label is None or claim_label not in issue.labels:
            return
        self._transport.request_json(
            "DELETE",
            (
                f"/repos/{quote(self._repo, safe='')}/issues/{issue.number}/labels/"
                f"{quote(claim_label, safe='')}"
            ),
        )

    def _fetch_issue(self, identity: IssueIdentity) -> GitHubIssue:
        if identity.native_issue_id is None:
            raise IssueLifecycleError(
                classification="github_issue_invalid",
                message="GitHub issue identity is missing native issue id",
            )
        payload = self._transport.request_json(
            "GET",
            f"/repos/{quote(self._repo, safe='')}/issues/{identity.native_issue_id}",
        )
        if not isinstance(payload, dict):
            raise TransportError(
                classification="issue_transport_error",
                message="GitHub issue API returned non-object payload",
            )
        issue = self._parse_issue(payload, require_eligibility=False)
        if issue is None:
            raise IssueUnavailableError(
                classification="github_issue_unavailable",
                message=(
                    f"GitHub issue {identity.display_ref or identity.native_issue_id} "
                    "is not claimable"
                ),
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
        issue = GitHubIssue(
            number=number,
            title=title,
            url=html_url,
            state=state,
            body=body or "",
            labels=labels,
            display_ref=f"{self._repo}#{number}",
            identity=IssueIdentity(
                provider_name="github",
                provider_source=self._repo,
                native_issue_id=str(number),
                display_ref=f"{self._repo}#{number}",
                source_url=html_url,
            ),
        )
        if require_eligibility and not self._is_eligible(issue.labels):
            return None
        return issue

    def _is_eligible(self, labels: tuple[str, ...]) -> bool:
        label_set = set(labels)
        if not all(label in label_set for label in self._config.github_labels):
            return False
        if (
            self._config.github_claim_label
            and self._config.github_claim_label in label_set
        ):
            return False
        if (
            self._config.github_done_label
            and self._config.github_done_label in label_set
        ):
            return False
        return True

    def _label_name(self, payload: object) -> str | None:
        if not isinstance(payload, dict):
            return None
        name = payload.get("name")
        return name if isinstance(name, str) else None
