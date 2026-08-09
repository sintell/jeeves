from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from jeeves_core.core.config import Config, PullRequestProviderConfig


@dataclass(frozen=True)
class PullRequestCreateRequest:
    title: str
    body: str
    head_branch: str
    draft: bool = False


@dataclass(frozen=True)
class PullRequestCreateResult:
    number: int
    url: str
    base_branch: str
    head_branch: str


@dataclass(frozen=True)
class PullRequestProviderError(Exception):
    classification: str
    message: str

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)


class PullRequestProvider(Protocol):
    def create_pull_request(
        self, request: PullRequestCreateRequest
    ) -> PullRequestCreateResult: ...


def configured_pull_request_provider(config: Config) -> PullRequestProvider | None:
    provider_config = config.pull_request_provider
    if provider_config is None:
        return None
    return pull_request_provider_from_config(provider_config)


def pull_request_provider_from_config(
    provider_config: PullRequestProviderConfig,
) -> PullRequestProvider:
    if provider_config.kind == "github":
        from jeeves_core.providers.github import GitHubPullRequestProvider

        return GitHubPullRequestProvider(provider_config)
    if provider_config.kind == "forgejo":
        from jeeves_core.providers.forgejo import ForgejoPullRequestProvider

        return ForgejoPullRequestProvider(provider_config)
    raise PullRequestProviderError(
        classification="pull_request_provider_unsupported",
        message=(
            "Pull request provider "
            f"{provider_config.provider_definition.label} is not supported; "
            "use github or forgejo"
        ),
    )
