from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

import jeeves_core.execution.loop as loop_module
from jeeves_core.core.config import (
    Config,
    IssueSourceConfig,
    OpenCodeConfig,
    PullRequestProviderConfig,
    RuntimeConfig,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.loop import run_iteration
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.forgejo import ForgejoPullRequestProvider
from jeeves_core.providers.github import GitHubPullRequestProvider
from jeeves_core.providers.http import JsonResponse
from jeeves_core.providers.pull_requests import (
    PullRequestCreateRequest,
    PullRequestProviderError,
    pull_request_provider_from_config,
)
from jeeves_core.providers.selection import find_next_issue


@pytest.fixture(autouse=True)
def bypass_postconditions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        loop_module,
        "validate_stage_postconditions",
        lambda **_kwargs: [],
    )
    yield


@pytest.fixture(autouse=True)
def isolate_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda _cwd=None: "main",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit",
        lambda _cwd=None: "abc123",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.ensure_clean_worktree",
        lambda *_args, **_kwargs: None,
    )
    yield tmp_path


class FakeBackend:
    def __init__(self, issue_file: Path) -> None:
        self._issue_file = issue_file
        self._runs = 0

    def run(self, _request: AgentRequest) -> AgentResult:
        self._runs += 1
        text = self._issue_file.read_text(encoding="utf-8")
        self._issue_file.write_text(text.replace("- [ ]", "- [x]", 1), encoding="utf-8")
        if self._runs == 1:
            report = "\n".join(
                [
                    "Implemented issue: Local issue",
                    "Branch: main",
                    "Changed files: issue.md",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        else:
            report = "\n".join(
                [
                    "Reviewed issue: Local issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        return AgentResult(
            returncode=0,
            report=report,
            usage=UsageTotals(total_tokens=3),
            elapsed_seconds=0.1,
        )


class GitHubPullRequestTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], object | None, str | None, bool]] = []

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        self.calls.append((path_segments, body, bearer_token, require_auth))
        return JsonResponse(
            201,
            "https://github.example/pulls/17",
            {},
            {"number": 17, "html_url": "https://github.example/pulls/17"},
        )


class ForgejoPullRequestTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], object | None, str | None, bool]] = []

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        self.calls.append((path_segments, body, bearer_token, require_auth))
        return JsonResponse(
            201,
            "https://forgejo.example/pulls/23",
            {},
            {"number": 23, "html_url": "https://forgejo.example/pulls/23"},
        )


def test_github_pull_request_provider_posts_branch_to_base_request() -> None:
    transport = GitHubPullRequestTransport()
    provider = GitHubPullRequestProvider(
        PullRequestProviderConfig(
            kind="github",
            repo="acme/widgets",
            base_branch="main",
            token_env="GITHUB_TOKEN",
        ),
        client=transport,
    )

    result = provider.create_pull_request(
        PullRequestCreateRequest(
            title="Add feature",
            body="Implements feature.",
            head_branch="feature/add-pr-provider",
            draft=True,
        )
    )

    assert result.number == 17
    assert result.base_branch == "main"
    assert transport.calls == [
        (
            ("repos", "acme", "widgets", "pulls"),
            {
                "title": "Add feature",
                "body": "Implements feature.",
                "head": "feature/add-pr-provider",
                "base": "main",
                "draft": True,
            },
            None,
            True,
        )
    ]


def test_forgejo_pull_request_provider_posts_branch_to_base_request() -> None:
    transport = ForgejoPullRequestTransport()
    provider = ForgejoPullRequestProvider(
        PullRequestProviderConfig(
            kind="forgejo",
            repo="acme/widgets",
            base_url="https://forgejo.example",
            base_branch="stable",
            token_env="FORGEJO_TOKEN",
        ),
        client=transport,
    )

    result = provider.create_pull_request(
        PullRequestCreateRequest(
            title="Ship fix",
            body="Fix body.",
            head_branch="fix/branch",
        )
    )

    assert result.number == 23
    assert result.base_branch == "stable"
    assert transport.calls == [
        (
            ("repos", "acme", "widgets", "pulls"),
            {
                "title": "Ship fix",
                "body": "Fix body.",
                "head": "fix/branch",
                "base": "stable",
                "draft": False,
            },
            None,
            True,
        )
    ]


def test_unsupported_pull_request_provider_raises_typed_error() -> None:
    with pytest.raises(PullRequestProviderError) as exc_info:
        pull_request_provider_from_config(
            PullRequestProviderConfig(
                kind="jira",
                source="https://jira.example.com",
                base_branch="main",
            )
        )

    assert exc_info.value.classification == "pull_request_provider_unsupported"
    assert "not supported" in exc_info.value.message


def test_run_iteration_does_not_create_pull_requests_automatically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue_file = tmp_path / "issue.md"
    issue_file.write_text(
        "# Issue 1: Local issue\n\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Finish work\n",
        encoding="utf-8",
    )
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(iterations=1, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        pull_request_provider=PullRequestProviderConfig(
            kind="github",
            repo="acme/widgets",
            base_branch="main",
            token_env="GITHUB_TOKEN",
        ),
    )
    selection = find_next_issue(config.issue_source)
    assert selection is not None
    monkeypatch.setattr(
        "jeeves_core.providers.pull_requests.pull_request_provider_from_config",
        lambda _config: (_ for _ in ()).throw(AssertionError("unexpected PR creation")),
    )

    with LogWriter(tmp_path / "run.log") as log:
        assert run_iteration(
            config,
            log,
            tmp_path,
            FakeBackend(issue_file),
            1,
            selection.issue_file,
            selection.text,
            issue_work_context=selection.work_context,
            issue_lifecycle=selection.lifecycle,
        )
