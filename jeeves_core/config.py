from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class IssueSourceConfig:
    issues_file: Path | None
    issues_dir: Path | None

    def issue_files(self) -> list[Path]:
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
        if self.issues_file is not None:
            return str(self.issues_file)
        if self.issues_dir is not None:
            return str(self.issues_dir)
        return "no issue source"


@dataclass(frozen=True)
class RuntimeConfig:
    instruction_file: Path
    iterations: int
    debug: bool
    keep_temp: bool


@dataclass(frozen=True)
class OpenCodeConfig:
    model: str


@dataclass(frozen=True)
class Config:
    issue_source: IssueSourceConfig
    runtime: RuntimeConfig
    opencode: OpenCodeConfig

    @property
    def issues_file(self) -> Path | None:
        return self.issue_source.issues_file

    @property
    def issues_dir(self) -> Path | None:
        return self.issue_source.issues_dir

    @property
    def instruction_file(self) -> Path:
        return self.runtime.instruction_file

    @property
    def iterations(self) -> int:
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
