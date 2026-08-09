from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

DisplayMode = Literal["auto", "plain", "tui"]
ProviderKind = Literal["local_file", "local_dir", "github", "forgejo", "jira"]
PullRequestProviderKind = Literal[
    "local_file",
    "local_dir",
    "github",
    "forgejo",
    "jira",
]
ISSUE_SOURCE_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class BudgetConfig:
    max_stage_tokens: int | None = None
    max_run_tokens: int | None = None
    max_stage_cost: float | None = None
    max_run_cost: float | None = None
    token_price_per_million: float | None = None


@dataclass(frozen=True)
class WorktreeConfig:
    root_dir: Path | None = None
    cleanup: bool = False


@dataclass(frozen=True)
class GitHubIssueSourceConfig:
    repo: str
    eligibility_labels: tuple[str, ...] = ()
    claim_label: str = "jeeves/in-progress"
    done_label: str = "jeeves/done"
    publish_result: bool = False
    token_env: str = "GITHUB_TOKEN"
    api_base_url: str = "https://api.github.com"


@dataclass(frozen=True)
class ForgejoIssueSourceConfig:
    base_url: str
    repo: str
    eligibility_labels: tuple[str, ...] = ()
    claim_label: str = "jeeves/in-progress"
    done_label: str = "jeeves/done"
    publish_result: bool = False
    token_env: str = "FORGEJO_TOKEN"


@dataclass(frozen=True)
class JiraIssueSourceConfig:
    base_url: str
    jql: str
    eligibility_labels: tuple[str, ...] = ()
    claim_label: str = "jeeves-in-progress"
    done_label: str = "jeeves-done"
    publish_result: bool = False
    bearer_token_env: str = "JIRA_BEARER_TOKEN"
    username_env: str = "JIRA_EMAIL"
    token_env: str = "JIRA_TOKEN"


@dataclass(frozen=True)
class PullRequestProviderDefinition:
    kind: PullRequestProviderKind
    label: str
    supported: bool


PULL_REQUEST_PROVIDER_REGISTRY: dict[
    PullRequestProviderKind, PullRequestProviderDefinition
] = {
    "github": PullRequestProviderDefinition(
        kind="github",
        label="GitHub pull requests",
        supported=True,
    ),
    "forgejo": PullRequestProviderDefinition(
        kind="forgejo",
        label="Forgejo pull requests",
        supported=True,
    ),
    "jira": PullRequestProviderDefinition(
        kind="jira",
        label="JIRA",
        supported=False,
    ),
    "local_file": PullRequestProviderDefinition(
        kind="local_file",
        label="local issue file",
        supported=False,
    ),
    "local_dir": PullRequestProviderDefinition(
        kind="local_dir",
        label="local issue directory",
        supported=False,
    ),
}


def pull_request_provider_registry() -> (
    dict[PullRequestProviderKind, PullRequestProviderDefinition]
):
    return dict(PULL_REQUEST_PROVIDER_REGISTRY)


@dataclass(frozen=True)
class PullRequestProviderConfig:
    kind: PullRequestProviderKind
    base_branch: str
    repo: str | None = None
    source: str | None = None
    token_env: str | None = None
    api_base_url: str | None = None
    base_url: str | None = None

    @property
    def provider_definition(self) -> PullRequestProviderDefinition:
        return PULL_REQUEST_PROVIDER_REGISTRY[self.kind]

    def description(self) -> str:
        if self.kind == "github":
            return f"GitHub repo {self.repo} base {self.base_branch}"
        if self.kind == "forgejo":
            return f"Forgejo repo {self.repo} base {self.base_branch}"
        location = self.source or self.repo or "unknown source"
        return f"{self.provider_definition.label} base {self.base_branch} at {location}"


@dataclass(frozen=True)
class IssueProviderDefinition:
    kind: ProviderKind
    label: str
    supports_local_issue_files: bool


PROVIDER_REGISTRY: dict[ProviderKind, IssueProviderDefinition] = {
    "local_file": IssueProviderDefinition(
        kind="local_file",
        label="local issue file",
        supports_local_issue_files=True,
    ),
    "local_dir": IssueProviderDefinition(
        kind="local_dir",
        label="local issue directory",
        supports_local_issue_files=True,
    ),
    "github": IssueProviderDefinition(
        kind="github",
        label="GitHub repository",
        supports_local_issue_files=False,
    ),
    "forgejo": IssueProviderDefinition(
        kind="forgejo",
        label="Forgejo repository",
        supports_local_issue_files=False,
    ),
    "jira": IssueProviderDefinition(
        kind="jira",
        label="JIRA search",
        supports_local_issue_files=False,
    ),
}


def provider_registry() -> dict[ProviderKind, IssueProviderDefinition]:
    return dict(PROVIDER_REGISTRY)


@dataclass(frozen=True)
class IssueSourceConfig:
    issues_file: Path | None
    issues_dir: Path | None
    publish_result: bool = False
    github: GitHubIssueSourceConfig | None = None
    forgejo: ForgejoIssueSourceConfig | None = None
    jira: JiraIssueSourceConfig | None = None

    @property
    def provider_kind(self) -> ProviderKind:
        if self.github is not None:
            return "github"
        if self.forgejo is not None:
            return "forgejo"
        if self.jira is not None:
            return "jira"
        if self.issues_dir is not None:
            return "local_dir"
        return "local_file"

    @property
    def provider_definition(self) -> IssueProviderDefinition:
        return PROVIDER_REGISTRY[self.provider_kind]

    @property
    def is_local(self) -> bool:
        return self.provider_definition.supports_local_issue_files

    def configured_provider_names(self) -> tuple[str, ...]:
        names: list[str] = []
        if self.issues_file is not None:
            names.append("local-file")
        if self.issues_dir is not None:
            names.append("local-dir")
        if self.github is not None:
            names.append("github")
        if self.forgejo is not None:
            names.append("forgejo")
        if self.jira is not None:
            names.append("jira")
        return tuple(names)

    @property
    def publish_result_enabled(self) -> bool:
        if self.github is not None:
            return self.github.publish_result
        if self.forgejo is not None:
            return self.forgejo.publish_result
        if self.jira is not None:
            return self.jira.publish_result
        return self.publish_result

    def issue_files(self) -> list[Path]:
        if not self.is_local:
            return []
        if self.issues_file is not None:
            return [self.issues_file]

        if self.issues_dir is None:
            return []

        return sorted(
            path
            for path in self.issues_dir.iterdir()
            if path.is_file() and os.access(path, os.R_OK)
        )

    def description(self) -> str:
        if self.github is not None:
            return f"GitHub repo {self.github.repo}"
        if self.forgejo is not None:
            return f"Forgejo repo {self.forgejo.repo} at {self.forgejo.base_url}"
        if self.jira is not None:
            return f"JIRA query at {self.jira.base_url}"
        if self.issues_file is not None:
            return str(self.issues_file)
        if self.issues_dir is not None:
            return str(self.issues_dir)
        return "no issue source"


@dataclass(frozen=True)
class JeevesJsonConfig:
    providers: dict[str, IssueSourceConfig]
    pull_request_providers: dict[str, PullRequestProviderConfig] = field(
        default_factory=dict
    )
    opencode: "OpenCodeConfig" = field(default_factory=lambda: OpenCodeConfig())


@dataclass(frozen=True)
class RuntimeConfig:
    iterations: int | None = None
    max_issue_cycles: int = 1
    planning_enabled: bool = True
    allow_large_no_planning: bool = False
    debug: bool = False
    keep_temp: bool = False
    display_mode: DisplayMode = "auto"
    dry_run: bool = False
    dry_run_artifact_dir: Path | None = None
    resume_manifest: Path | None = None
    budgets: BudgetConfig = BudgetConfig()
    quality_gates: tuple[str, ...] = ()
    redaction_patterns: tuple[str, ...] = ()
    worktree: WorktreeConfig = WorktreeConfig()

    def __post_init__(self) -> None:
        from jeeves_core.core.config_validation import validate_display_mode

        validate_display_mode(self.display_mode)
        if self.max_issue_cycles < 1:
            raise ValueError("max_issue_cycles must be at least 1")

    def resolved_display_mode(
        self, *, stdout_isatty: bool | None = None
    ) -> Literal["plain", "tui"]:
        if self.display_mode != "auto":
            return self.display_mode
        if stdout_isatty is None:
            stdout_isatty = os.isatty(1)
        return "tui" if stdout_isatty else "plain"

    @property
    def instruction_text(self) -> str:
        return DEFAULT_INSTRUCTIONS


@dataclass(frozen=True)
class OpenCodeConfig:
    model: str = "openai/gpt-5.4"
    model_overrides: "OpenCodeModelOverrides" = field(
        default_factory=lambda: OpenCodeModelOverrides()
    )

    def model_for_stage(self, stage_name: str) -> str:
        return self.model_overrides.for_stage(stage_name) or self.model


@dataclass(frozen=True)
class OpenCodeModelOverrides:
    planning: str | None = None
    implementation: str | None = None
    review: str | None = None
    commit_message: str | None = None
    pr_title: str | None = None
    pr_body: str | None = None

    def for_stage(self, stage_name: str) -> str | None:
        if stage_name == "planning":
            return self.planning
        if stage_name == "implementation":
            return self.implementation
        if stage_name == "review":
            return self.review
        if stage_name == "commit_message":
            return self.commit_message
        if stage_name == "pr_title":
            return self.pr_title
        if stage_name == "pr_body":
            return self.pr_body
        return None


@dataclass(init=False, frozen=True)
class Config:
    issue_source: IssueSourceConfig
    runtime: RuntimeConfig
    opencode: OpenCodeConfig
    pull_request_provider: PullRequestProviderConfig | None

    def __init__(
        self,
        issues_file: Path | None = None,
        issues_dir: Path | None = None,
        iterations: int | None = None,
        model: str | None = None,
        debug: bool = False,
        keep_temp: bool = False,
        display_mode: DisplayMode = "auto",
        dry_run: bool = False,
        dry_run_artifact_dir: Path | None = None,
        max_stage_tokens: int | None = None,
        max_run_tokens: int | None = None,
        max_stage_cost: float | None = None,
        max_run_cost: float | None = None,
        token_price_per_million: float | None = None,
        quality_gates: tuple[str, ...] = (),
        redaction_patterns: tuple[str, ...] = (),
        worktree_dir: Path | None = None,
        cleanup_worktree: bool = False,
        max_issue_cycles: int = 1,
        planning_enabled: bool = True,
        allow_large_no_planning: bool = False,
        *,
        issue_source: IssueSourceConfig | None = None,
        runtime: RuntimeConfig | None = None,
        opencode: OpenCodeConfig | None = None,
        pull_request_provider: PullRequestProviderConfig | None = None,
    ) -> None:
        if issue_source is not None or runtime is not None or opencode is not None:
            if issue_source is None or runtime is None or opencode is None:
                raise TypeError(
                    "issue_source, runtime, and opencode must be provided together"
                )
            if (
                issues_file is not None
                or issues_dir is not None
                or iterations is not None
                or max_issue_cycles != 1
                or planning_enabled is not True
                or allow_large_no_planning
                or model is not None
                or debug
                or keep_temp
                or display_mode != "auto"
                or dry_run
                or dry_run_artifact_dir is not None
                or max_stage_tokens is not None
                or max_run_tokens is not None
                or max_stage_cost is not None
                or max_run_cost is not None
                or token_price_per_million is not None
                or redaction_patterns
                or worktree_dir is not None
                or cleanup_worktree
            ):
                raise TypeError(
                    "use either composed config objects or flat Config fields, not both"
                )
        else:
            issue_source = IssueSourceConfig(
                issues_file=issues_file,
                issues_dir=issues_dir,
            )
            runtime = RuntimeConfig(
                iterations=iterations,
                max_issue_cycles=max_issue_cycles,
                planning_enabled=planning_enabled,
                allow_large_no_planning=allow_large_no_planning,
                debug=debug,
                keep_temp=keep_temp,
                display_mode=display_mode,
                dry_run=dry_run,
                dry_run_artifact_dir=dry_run_artifact_dir,
                budgets=BudgetConfig(
                    max_stage_tokens=max_stage_tokens,
                    max_run_tokens=max_run_tokens,
                    max_stage_cost=max_stage_cost,
                    max_run_cost=max_run_cost,
                    token_price_per_million=token_price_per_million,
                ),
                quality_gates=tuple(quality_gates),
                redaction_patterns=tuple(redaction_patterns),
                worktree=WorktreeConfig(
                    root_dir=worktree_dir,
                    cleanup=cleanup_worktree,
                ),
            )
            opencode = OpenCodeConfig(model=model or "openai/gpt-5.4")

        object.__setattr__(self, "issue_source", issue_source)
        object.__setattr__(self, "runtime", runtime)
        object.__setattr__(self, "opencode", opencode)
        object.__setattr__(self, "pull_request_provider", pull_request_provider)

    @property
    def issues_file(self) -> Path | None:
        return self.issue_source.issues_file

    @property
    def issues_dir(self) -> Path | None:
        return self.issue_source.issues_dir

    @property
    def github(self) -> GitHubIssueSourceConfig | None:
        return self.issue_source.github

    @property
    def forgejo(self) -> ForgejoIssueSourceConfig | None:
        return self.issue_source.forgejo

    @property
    def jira(self) -> JiraIssueSourceConfig | None:
        return self.issue_source.jira

    @property
    def iterations(self) -> int | None:
        return self.runtime.iterations

    @property
    def model(self) -> str:
        return self.opencode.model

    @property
    def debug(self) -> bool:
        return self.runtime.debug

    @property
    def keep_temp(self) -> bool:
        return self.runtime.keep_temp

    @property
    def budgets(self) -> BudgetConfig:
        return self.runtime.budgets

    @property
    def quality_gates(self) -> tuple[str, ...]:
        return self.runtime.quality_gates
