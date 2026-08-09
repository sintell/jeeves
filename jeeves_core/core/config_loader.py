from __future__ import annotations

import json
from pathlib import Path

from jeeves_core.core.config_schema import (
    PROVIDER_REGISTRY,
    PULL_REQUEST_PROVIDER_REGISTRY,
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JeevesJsonConfig,
    JiraIssueSourceConfig,
    OpenCodeConfig,
    OpenCodeModelOverrides,
    PullRequestProviderConfig,
)


class JeevesConfigError(ValueError):
    pass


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


def _optional_nullable_string(
    provider_name: str,
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
) -> str | None:
    if field_name not in data or data[field_name] is None:
        return None
    value = data[field_name]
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


def _optional_root_string(
    data: dict[str, object],
    field_name: str,
    *,
    path: Path,
    default: str | None = None,
) -> str | None:
    value = data.get(field_name, default)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise _config_error(
            path,
            f"config field {field_name!r} must be a non-empty string",
        )
    return value


def _load_opencode_config(data: dict[str, object], *, path: Path) -> OpenCodeConfig:
    opencode_value = data.get("opencode")
    if opencode_value is None:
        return OpenCodeConfig()
    opencode_data = _require_object(
        opencode_value,
        path=path,
        context="config field 'opencode'",
    )
    model = _optional_root_string(
        opencode_data,
        "model",
        path=path,
        default=OpenCodeConfig().model,
    )
    allowed_fields = {
        "model",
        "planning",
        "implementation",
        "review",
        "commit_message",
        "pr_title",
        "pr_body",
    }
    unknown_fields = sorted(set(opencode_data) - allowed_fields)
    if unknown_fields:
        raise _config_error(
            path,
            "config field 'opencode' contains unknown fields: "
            + ", ".join(repr(name) for name in unknown_fields),
        )
    return OpenCodeConfig(
        model=model or OpenCodeConfig().model,
        model_overrides=OpenCodeModelOverrides(
            planning=_optional_root_string(opencode_data, "planning", path=path),
            implementation=_optional_root_string(
                opencode_data, "implementation", path=path
            ),
            review=_optional_root_string(opencode_data, "review", path=path),
            commit_message=_optional_root_string(
                opencode_data, "commit_message", path=path
            ),
            pr_title=_optional_root_string(opencode_data, "pr_title", path=path),
            pr_body=_optional_root_string(opencode_data, "pr_body", path=path),
        ),
    )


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
                provider_name,
                data,
                "issues_file",
                path=path,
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


def _pull_request_provider_from_provider_entry(
    provider_name: str,
    data: dict[str, object],
    *,
    path: Path,
) -> PullRequestProviderConfig:
    kind = _require_string(provider_name, data, "kind", path=path)
    if kind == "github":
        return PullRequestProviderConfig(
            kind="github",
            repo=_require_string(provider_name, data, "repo", path=path),
            base_branch=_require_string(provider_name, data, "base_branch", path=path),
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
        )
    if kind == "forgejo":
        return PullRequestProviderConfig(
            kind="forgejo",
            repo=_require_string(provider_name, data, "repo", path=path),
            base_url=_require_string(provider_name, data, "base_url", path=path),
            base_branch=_require_string(provider_name, data, "base_branch", path=path),
            token_env=_optional_string(
                provider_name,
                data,
                "token_env",
                path=path,
                default="FORGEJO_TOKEN",
            ),
        )
    if kind == "jira":
        return PullRequestProviderConfig(
            kind="jira",
            source=_require_string(provider_name, data, "source", path=path),
            base_branch=_require_string(provider_name, data, "base_branch", path=path),
            token_env=_optional_nullable_string(
                provider_name,
                data,
                "token_env",
                path=path,
            ),
            base_url=_optional_nullable_string(
                provider_name,
                data,
                "base_url",
                path=path,
            ),
        )
    if kind == "local_file":
        return PullRequestProviderConfig(
            kind="local_file",
            source=_require_string(provider_name, data, "source", path=path),
            base_branch=_require_string(provider_name, data, "base_branch", path=path),
            token_env=_optional_nullable_string(
                provider_name,
                data,
                "token_env",
                path=path,
            ),
            base_url=_optional_nullable_string(
                provider_name,
                data,
                "base_url",
                path=path,
            ),
        )
    if kind == "local_dir":
        return PullRequestProviderConfig(
            kind="local_dir",
            source=_require_string(provider_name, data, "source", path=path),
            base_branch=_require_string(provider_name, data, "base_branch", path=path),
            token_env=_optional_nullable_string(
                provider_name,
                data,
                "token_env",
                path=path,
            ),
            base_url=_optional_nullable_string(
                provider_name,
                data,
                "base_url",
                path=path,
            ),
        )
    expected = ", ".join(sorted(PULL_REQUEST_PROVIDER_REGISTRY))
    raise _config_error(
        path,
        (
            f"pull_request_provider {provider_name!r} kind {kind!r} is invalid; "
            f"expected one of {expected}"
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
            path,
            f"cannot read config file ({error.strerror or error})",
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
    pull_request_providers = _require_object(
        data.get("pull_request_providers", {}),
        path=path,
        context="config field 'pull_request_providers'",
    )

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
    resolved_pull_request_providers: dict[str, PullRequestProviderConfig] = {}
    for provider_name, provider_value in pull_request_providers.items():
        if not provider_name:
            raise _config_error(
                path,
                "pull request provider names must be non-empty strings",
            )
        provider_data = _require_object(
            provider_value,
            path=path,
            context=f"pull_request_provider {provider_name!r}",
        )
        resolved_pull_request_providers[provider_name] = (
            _pull_request_provider_from_provider_entry(
                provider_name,
                provider_data,
                path=path,
            )
        )
    return JeevesJsonConfig(
        providers=resolved,
        pull_request_providers=resolved_pull_request_providers,
        opencode=_load_opencode_config(data, path=path),
    )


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


def load_opencode_from_json_config(config_path: Path) -> OpenCodeConfig:
    return load_jeeves_json_config(config_path).opencode


def load_pull_request_provider_from_json_config(
    config_path: Path,
    provider_name: str,
) -> PullRequestProviderConfig:
    config = load_jeeves_json_config(config_path)
    try:
        return config.pull_request_providers[provider_name]
    except KeyError as error:
        available = ", ".join(sorted(config.pull_request_providers)) or "none"
        raise _config_error(
            config_path,
            "unknown pull request provider "
            f"{provider_name!r}; available pull request providers: {available}",
        ) from error
