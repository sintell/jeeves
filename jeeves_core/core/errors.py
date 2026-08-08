from __future__ import annotations

import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from jeeves_core.core.reports import UsageTotals


@dataclass(frozen=True)
class FailureDetails:
    classification: str | None
    message: str
    issue_title: str | None = None
    stage: str | None = None
    artifact_paths: tuple[Path, ...] = ()
    backend_usage: UsageTotals | None = None
    backend_returncode: int | None = None
    elapsed_seconds: float | None = None

    def display_message(self) -> str:
        if self.classification is None:
            return self.message
        return f"{self.classification}: {self.message}"

    def log_message(self) -> str:
        parts = [
            "Failure:",
            f"category={self.classification or 'unclassified'}",
            f"message={self.message!r}",
        ]
        if self.issue_title is not None:
            parts.append(f"issue_title={self.issue_title!r}")
        if self.stage is not None:
            parts.append(f"stage={self.stage}")
        if self.artifact_paths:
            parts.append(
                "artifacts=" + ",".join(str(path) for path in self.artifact_paths)
            )
        return " ".join(parts)


class JeevesExit(SystemExit):
    def __init__(self, details: FailureDetails) -> None:
        super().__init__(1)
        self.details = details


def format_exception_message(error: BaseException) -> str:
    detail = str(error)
    if detail:
        return f"{type(error).__name__}: {detail}"
    return type(error).__name__


def internal_harness_error_message(error: BaseException) -> str:
    return f"internal harness error: {format_exception_message(error)}"


def format_exception_traceback(error: BaseException) -> str:
    return "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    ).rstrip()


def die(
    message: str,
    *,
    classification: str | None = None,
    issue_title: str | None = None,
    stage: str | None = None,
    artifact_paths: tuple[Path, ...] = (),
) -> NoReturn:
    details = FailureDetails(
        classification=classification,
        message=message,
        issue_title=issue_title,
        stage=stage,
        artifact_paths=artifact_paths,
    )
    print(f"jeeves: {details.display_message()}", file=sys.stderr)
    raise JeevesExit(details)
