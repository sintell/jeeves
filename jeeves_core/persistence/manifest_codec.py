from __future__ import annotations

import importlib
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import Any, cast

from jeeves_core.core.config_schema import (
    IssueSourceConfig,
    OpenCodeConfig,
    PullRequestProviderConfig,
)
from jeeves_core.issues.acceptance import (
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
)


def serialize_acceptance_criteria_items(
    acceptance_criteria_items: tuple[AcceptanceCriterionItem, ...],
) -> list[dict[str, object]]:
    return [asdict(item) for item in acceptance_criteria_items]


def serialize_acceptance_records(
    acceptance_records: tuple[AcceptanceCriterionRecord, ...],
) -> list[dict[str, object]]:
    return [asdict(record) for record in acceptance_records]


def _json_safe_value(value: object) -> object:
    if is_dataclass(value):
        return {
            "__type__": "dataclass",
            "module": type(value).__module__,
            "qualname": type(value).__qualname__,
            "fields": {
                field.name: _json_safe_value(getattr(value, field.name))
                for field in fields(value)
            },
        }
    if isinstance(value, Path):
        return {"__type__": "path", "value": str(value)}
    if isinstance(value, tuple):
        return {
            "__type__": "tuple",
            "items": [_json_safe_value(item) for item in value],
        }
    if isinstance(value, list):
        return [_json_safe_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe_value(item) for key, item in value.items()}
    return value


def _restore_json_safe_value(value: object) -> object:
    if isinstance(value, dict):
        value_type = value.get("__type__")
        if value_type == "path":
            raw_path = value.get("value")
            if not isinstance(raw_path, str) or not raw_path:
                raise TypeError("manifest issue source path value must be non-empty")
            return Path(raw_path)
        if value_type == "tuple":
            raw_items = value.get("items")
            if not isinstance(raw_items, list):
                raise TypeError("manifest issue source tuple items must be a list")
            return tuple(_restore_json_safe_value(item) for item in raw_items)
        if value_type == "dataclass":
            module_name = value.get("module")
            qualname = value.get("qualname")
            raw_fields = value.get("fields")
            if not isinstance(module_name, str) or not module_name:
                raise TypeError("manifest dataclass module must be a non-empty string")
            if not isinstance(qualname, str) or not qualname:
                raise TypeError(
                    "manifest dataclass qualname must be a non-empty string"
                )
            if not isinstance(raw_fields, dict):
                raise TypeError("manifest dataclass fields must be an object")
            dataclass_type: Any = importlib.import_module(module_name)
            for attribute in qualname.split("."):
                if attribute == "<locals>":
                    raise TypeError(
                        "manifest dataclass qualname cannot contain <locals>"
                    )
                dataclass_type = getattr(dataclass_type, attribute)
            if not isinstance(dataclass_type, type) or not is_dataclass(dataclass_type):
                raise TypeError("manifest dataclass class must be a dataclass type")
            return cast(
                Any,
                dataclass_type(
                    **{
                        str(field_name): _restore_json_safe_value(field_value)
                        for field_name, field_value in raw_fields.items()
                    }
                ),
            )
        return {str(key): _restore_json_safe_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_json_safe_value(item) for item in value]
    return value


def serialize_issue_source_config(issue_source: IssueSourceConfig) -> dict[str, object]:
    if not is_dataclass(issue_source):
        raise TypeError("issue source must be a dataclass instance")
    return {
        "module": type(issue_source).__module__,
        "qualname": type(issue_source).__qualname__,
        "fields": {
            field.name: _json_safe_value(getattr(issue_source, field.name))
            for field in fields(issue_source)
        },
    }


def deserialize_issue_source_config(payload: object) -> IssueSourceConfig:
    if not isinstance(payload, dict):
        raise TypeError("manifest issue source entry must be an object")
    module_name = payload.get("module")
    qualname = payload.get("qualname")
    raw_fields = payload.get("fields")
    if not isinstance(module_name, str) or not module_name:
        raise TypeError("manifest issue source module must be a non-empty string")
    if not isinstance(qualname, str) or not qualname:
        raise TypeError("manifest issue source qualname must be a non-empty string")
    if not isinstance(raw_fields, dict):
        raise TypeError("manifest issue source fields must be an object")
    issue_source_class: Any = importlib.import_module(module_name)
    for attribute in qualname.split("."):
        if attribute == "<locals>":
            raise TypeError("manifest issue source qualname cannot contain <locals>")
        issue_source_class = getattr(issue_source_class, attribute)
    if not isinstance(issue_source_class, type) or not issubclass(
        issue_source_class, IssueSourceConfig
    ):
        raise TypeError(
            "manifest issue source class must be an IssueSourceConfig subclass"
        )
    restored_fields = {
        str(field_name): _restore_json_safe_value(field_value)
        for field_name, field_value in raw_fields.items()
    }
    issue_source_factory = cast(Any, issue_source_class)
    return cast(IssueSourceConfig, issue_source_factory(**restored_fields))


def serialize_pull_request_provider_config(
    pull_request_provider: PullRequestProviderConfig | None,
) -> dict[str, object] | None:
    if pull_request_provider is None:
        return None
    if not is_dataclass(pull_request_provider):
        raise TypeError("pull request provider must be a dataclass instance")
    return {
        "module": type(pull_request_provider).__module__,
        "qualname": type(pull_request_provider).__qualname__,
        "fields": {
            field.name: _json_safe_value(getattr(pull_request_provider, field.name))
            for field in fields(pull_request_provider)
        },
    }


def deserialize_pull_request_provider_config(
    payload: object,
) -> PullRequestProviderConfig | None:
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise TypeError("manifest pull request provider entry must be an object")
    module_name = payload.get("module")
    qualname = payload.get("qualname")
    raw_fields = payload.get("fields")
    if not isinstance(module_name, str) or not module_name:
        raise TypeError(
            "manifest pull request provider module must be a non-empty string"
        )
    if not isinstance(qualname, str) or not qualname:
        raise TypeError(
            "manifest pull request provider qualname must be a non-empty string"
        )
    if not isinstance(raw_fields, dict):
        raise TypeError("manifest pull request provider fields must be an object")
    provider_class: Any = importlib.import_module(module_name)
    for attribute in qualname.split("."):
        if attribute == "<locals>":
            raise TypeError(
                "manifest pull request provider qualname cannot contain <locals>"
            )
        provider_class = getattr(provider_class, attribute)
    if not isinstance(provider_class, type) or not issubclass(
        provider_class, PullRequestProviderConfig
    ):
        raise TypeError(
            "manifest pull request provider class must be PullRequestProviderConfig"
        )
    restored_fields = {
        str(field_name): _restore_json_safe_value(field_value)
        for field_name, field_value in raw_fields.items()
    }
    provider_factory = cast(Any, provider_class)
    return cast(PullRequestProviderConfig, provider_factory(**restored_fields))


def serialize_opencode_config(opencode: OpenCodeConfig) -> dict[str, object]:
    if not is_dataclass(opencode):
        raise TypeError("OpenCode config must be a dataclass instance")
    return {
        "module": type(opencode).__module__,
        "qualname": type(opencode).__qualname__,
        "fields": {
            field.name: _json_safe_value(getattr(opencode, field.name))
            for field in fields(opencode)
        },
    }


def deserialize_opencode_config(payload: object) -> OpenCodeConfig:
    if not isinstance(payload, dict):
        raise TypeError("manifest OpenCode config entry must be an object")
    module_name = payload.get("module")
    qualname = payload.get("qualname")
    raw_fields = payload.get("fields")
    if not isinstance(module_name, str) or not module_name:
        raise TypeError("manifest OpenCode config module must be a non-empty string")
    if not isinstance(qualname, str) or not qualname:
        raise TypeError("manifest OpenCode config qualname must be a non-empty string")
    if not isinstance(raw_fields, dict):
        raise TypeError("manifest OpenCode config fields must be an object")
    opencode_class: Any = importlib.import_module(module_name)
    for attribute in qualname.split("."):
        if attribute == "<locals>":
            raise TypeError("manifest OpenCode config qualname cannot contain <locals>")
        opencode_class = getattr(opencode_class, attribute)
    if not isinstance(opencode_class, type) or not issubclass(
        opencode_class, OpenCodeConfig
    ):
        raise TypeError(
            "manifest OpenCode config class must be an OpenCodeConfig subclass"
        )
    restored_fields = {
        str(field_name): _restore_json_safe_value(field_value)
        for field_name, field_value in raw_fields.items()
    }
    opencode_factory = cast(Any, opencode_class)
    return cast(OpenCodeConfig, opencode_factory(**restored_fields))
