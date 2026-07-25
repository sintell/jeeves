from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    issues_file: Path | None
    issues_dir: Path | None
    instruction_file: Path
    iterations: int
    model: str
    debug: bool
    keep_temp: bool
