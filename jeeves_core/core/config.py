from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

DisplayMode = Literal["auto", "plain", "tui"]
ProviderKind = Literal["local_file", "local_dir", "github", "forgejo", "jira"]
VALID_DISPLAY_MODES = frozenset(("auto", "plain", "tui"))
ISSUE_SOURCE_POLL_SECONDS = 1.0


class JeevesConfigError(ValueError):
    pass


def validate_display_mode(display_mode: str) -> DisplayMode:
    if display_mode not in VALID_DISPLAY_MODES:
        expected = ", ".join(sorted(VALID_DISPLAY_MODES))
        raise ValueError(
            f"display_mode must be one of {expected}; got {display_mode!r}"
        )
    return cast(DisplayMode, display_mode)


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


def _config_error(path: Path, message: str) -> JeevesConfigError:
    return JeevesConfigError(f"{path}: {message}")


def _require_object(
    value: object,
    *,
    path: Path,
    context: str,
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _config_error(path, f"{context} must be a JSON object")
    return {str(key): item for key, item in value.items()}


def _require_string(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
) -> str:
    value = data.get(field_name)
    if not isinstance(value, str) or not value:
        raise _config_error(
            path,
            (
                f"provider {provider_name!r} field {field_name!r} must be "
                "a non-empty string"
            ),
        )
    return value


def _optional_string(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
    default: str,
) -> str:
    value = data.get(field_name, default)
    if not isinstance(value, str) or not value:
        raise _config_error(
            path,
            (
                f"provider {provider_name!r} field {field_name!r} must be "
                "a non-empty string"
            ),
        )
    return value


def _optional_string_list(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
) -> tuple[str, ...]:
    value = data.get(field_name, [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item for item in value
    ):
        raise _config_error(
            path,
            (
                f"provider {provider_name!r} field {field_name!r} must be "
                "an array of non-empty strings"
            ),
        )
    return tuple(value)


def _optional_bool(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
    default: bool,
) -> bool:
    value = data.get(field_name, default)
    if not isinstance(value, bool):
        raise _config_error(
            path,
            f"provider {provider_name!r} field {field_name!r} must be a boolean",
        )
    return value


def _resolve_provider_path(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
) -> Path:
    raw_value = _require_string(provider_name, data, field_name, path=path)
    provider_path = Path(raw_value)
    if provider_path.is_absolute():
        return provider_path
    return (path.parent / provider_path).resolve()


def _issue_source_from_provider_entry(
    provider_name: str,
    data: dict[str, object],
    *,
    path: Path,
) -> IssueSourceConfig:
    kind = _require_string(provider_name, data, "kind", path=path)
    if kind == "local_file":
        return IssueSourceConfig(
            issues_file=_resolve_provider_path(
                provider_name, data, "issues_file", path=path
            ),
            issues_dir=None,
            publish_result=_optional_bool(
                provider_name,
                data,
                "publish_result",
                path=path,
                default=False,
            ),
        )
    if kind == "local_dir":
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=_resolve_provider_path(
                provider_name,
                data,
                "issues_dir",
                path=path,
            ),
            publish_result=_optional_bool(
                provider_name,
                data,
                "publish_result",
                path=path,
                default=False,
            ),
        )
    if kind == "github":
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo=_require_string(provider_name, data, "repo", path=path),
                eligibility_labels=_optional_string_list(
                    provider_name, data, "eligibility_labels", path=path
                ),
                claim_label=_optional_string(
                    provider_name,
                    data,
                    "claim_label",
                    path=path,
                    default="jeeves/in-progress",
                ),
                done_label=_optional_string(
                    provider_name,
                    data,
                    "done_label",
                    path=path,
                    default="jeeves/done",
                ),
                publish_result=_optional_bool(
                    provider_name,
                    data,
                    "publish_result",
                    path=path,
                    default=False,
                ),
                token_env=_optional_string(
                    provider_name,
                    data,
                    "token_env",
                    path=path,
                    default="GITHUB_TOKEN",
                ),
                api_base_url=_optional_string(
                    provider_name,
                    data,
                    "api_base_url",
                    path=path,
                    default="https://api.github.com",
                ),
            ),
        )
    if kind == "forgejo":
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            forgejo=ForgejoIssueSourceConfig(
                base_url=_require_string(provider_name, data, "base_url", path=path),
                repo=_require_string(provider_name, data, "repo", path=path),
                eligibility_labels=_optional_string_list(
                    provider_name, data, "eligibility_labels", path=path
                ),
                claim_label=_optional_string(
                    provider_name,
                    data,
                    "claim_label",
                    path=path,
                    default="jeeves/in-progress",
                ),
                done_label=_optional_string(
                    provider_name,
                    data,
                    "done_label",
                    path=path,
                    default="jeeves/done",
                ),
                publish_result=_optional_bool(
                    provider_name,
                    data,
                    "publish_result",
                    path=path,
                    default=False,
                ),
                token_env=_optional_string(
                    provider_name,
                    data,
                    "token_env",
                    path=path,
                    default="FORGEJO_TOKEN",
                ),
            ),
        )
    if kind == "jira":
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            jira=JiraIssueSourceConfig(
                base_url=_require_string(provider_name, data, "base_url", path=path),
                jql=_require_string(provider_name, data, "jql", path=path),
                eligibility_labels=_optional_string_list(
                    provider_name, data, "eligibility_labels", path=path
                ),
                claim_label=_optional_string(
                    provider_name,
                    data,
                    "claim_label",
                    path=path,
                    default="jeeves-in-progress",
                ),
                done_label=_optional_string(
                    provider_name,
                    data,
                    "done_label",
                    path=path,
                    default="jeeves-done",
                ),
                publish_result=_optional_bool(
                    provider_name,
                    data,
                    "publish_result",
                    path=path,
                    default=False,
                ),
                bearer_token_env=_optional_string(
                    provider_name,
                    data,
                    "bearer_token_env",
                    path=path,
                    default="JIRA_BEARER_TOKEN",
                ),
                username_env=_optional_string(
                    provider_name,
                    data,
                    "username_env",
                    path=path,
                    default="JIRA_EMAIL",
                ),
                token_env=_optional_string(
                    provider_name,
                    data,
                    "token_env",
                    path=path,
                    default="JIRA_TOKEN",
                ),
            ),
        )
    expected = ", ".join(sorted(PROVIDER_REGISTRY))
    raise _config_error(
        path,
        (
            f"provider {provider_name!r} kind {kind!r} is invalid; expected "
            f"one of {expected}"
        ),
    )


def load_jeeves_json_config(path: Path) -> JeevesJsonConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise _config_error(path, "config file not found") from None
    except json.JSONDecodeError as error:
        raise _config_error(
            path,
            f"config file is not valid JSON ({error.msg})",
        ) from error
    except OSError as error:
        raise _config_error(
            path, f"cannot read config file ({error.strerror or error})"
        ) from error

    data = _require_object(payload, path=path, context="config file")
    providers_value = data.get("providers")
    providers = _require_object(
        providers_value,
        path=path,
        context="config field 'providers'",
    )
    if not providers:
        raise _config_error(path, "config field 'providers' must not be empty")

    resolved: dict[str, IssueSourceConfig] = {}
    for provider_name, provider_value in providers.items():
        if not provider_name:
            raise _config_error(path, "provider names must be non-empty strings")
        provider_data = _require_object(
            provider_value,
            path=path,
            context=f"provider {provider_name!r}",
        )
        resolved[provider_name] = _issue_source_from_provider_entry(
            provider_name,
            provider_data,
            path=path,
        )
    return JeevesJsonConfig(providers=resolved)


def load_issue_source_from_json_config(
    config_path: Path,
    provider_name: str,
) -> IssueSourceConfig:
    config = load_jeeves_json_config(config_path)
    try:
        return config.providers[provider_name]
    except KeyError as error:
        available = ", ".join(sorted(config.providers))
        raise _config_error(
            config_path,
            f"unknown provider {provider_name!r}; available providers: {available}",
        ) from error


@dataclass(frozen=True)
class RuntimeConfig:
    iterations: int | None = None
    max_issue_cycles: int = 1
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
    model: str


@dataclass(init=False, frozen=True)
class Config:
    issue_source: IssueSourceConfig
    runtime: RuntimeConfig
    opencode: OpenCodeConfig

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
        *,
        issue_source: IssueSourceConfig | None = None,
        runtime: RuntimeConfig | None = None,
        opencode: OpenCodeConfig | None = None,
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
