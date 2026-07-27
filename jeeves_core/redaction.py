from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

REDACTED_TEXT = "[REDACTED]"
REDACTED_PRIVATE_KEY = "[REDACTED PRIVATE KEY]"

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(?P<prefix>authorization\s*:\s*bearer|bearer)\s+(?P<value>[A-Za-z0-9._~+/=-]+)"
)
_PROVIDER_TOKEN_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b"),
)
_SECRET_NAME_PATTERN = (
    r"(?:"
    r"api(?:_|-)?key"
    r"|access(?:_|-)?token"
    r"|auth(?:_|-)?token"
    r"|bearer(?:_|-)?token"
    r"|refresh(?:_|-)?token"
    r"|session(?:_|-)?token"
    r"|client(?:_|-)?secret"
    r"|secret(?:_|-)?key"
    r"|password"
    r"|passwd"
    r"|pwd"
    r"|openai(?:_|-)?api(?:_|-)?key"
    r"|github(?:_|-)?token"
    r"|aws(?:_|-)?secret(?:_|-)?access(?:_|-)?key"
    r")"
)
_SECRET_VARIABLE_NAME_PATTERN = (
    rf"(?:{_SECRET_NAME_PATTERN}|(?:[A-Za-z][A-Za-z0-9]*[_-])+{_SECRET_NAME_PATTERN})"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    rf"(?i)(?P<name>\b(?:export\s+)?{_SECRET_VARIABLE_NAME_PATTERN}\b)(?P<spacing>\s*[:=]\s*)(?P<quote>['\"]?)(?P<value>[^\s'\",;]+)(?P=quote)"
)
_SENSITIVE_HEADER_VALUE_RE = re.compile(
    r"(?im)^(?P<name>(?:x-api-key|x-auth-token|private-token)\s*:\s*)(?P<value>.+)$"
)


def _replace_assignment(match: re.Match[str]) -> str:
    quote = match.group("quote")
    return (
        f"{match.group('name')}{match.group('spacing')}"
        f"{quote}{REDACTED_TEXT}{quote}"
    )


@dataclass(frozen=True)
class Redactor:
    custom_patterns: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def from_patterns(cls, patterns: Sequence[str] = ()) -> "Redactor":
        compiled: list[re.Pattern[str]] = []
        for pattern in patterns:
            compiled.append(re.compile(pattern, re.MULTILINE | re.DOTALL))
        return cls(custom_patterns=tuple(compiled))

    def redact(self, text: str) -> str:
        redacted = _PRIVATE_KEY_BLOCK_RE.sub(REDACTED_PRIVATE_KEY, text)
        redacted = _SENSITIVE_HEADER_VALUE_RE.sub(
            lambda match: f"{match.group('name')}{REDACTED_TEXT}",
            redacted,
        )
        redacted = _BEARER_TOKEN_RE.sub(
            lambda match: f"{match.group('prefix')} {REDACTED_TEXT}",
            redacted,
        )
        redacted = _SECRET_ASSIGNMENT_RE.sub(_replace_assignment, redacted)
        for pattern in _PROVIDER_TOKEN_PATTERNS:
            redacted = pattern.sub(REDACTED_TEXT, redacted)
        for pattern in self.custom_patterns:
            redacted = pattern.sub(REDACTED_TEXT, redacted)
        return redacted

    def redact_object(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {key: self.redact_object(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact_object(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_object(item) for item in value]
        return value


def build_redactor(patterns: Sequence[str] = ()) -> Redactor:
    return Redactor.from_patterns(patterns)
