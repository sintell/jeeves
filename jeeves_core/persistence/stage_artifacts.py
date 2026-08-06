from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class StageArtifactStore:
    attempt_dir: Path

    @classmethod
    def for_attempt(
        cls,
        root_dir: Path,
        iteration_number: int,
        stage_slug: str,
        *,
        attempt_number: int = 1,
    ) -> "StageArtifactStore":
        name = f"iteration-{iteration_number:03d}-{stage_slug}"
        if attempt_number > 1:
            name += f"-attempt-{attempt_number:02d}"
        return cls(root_dir / name)

    def path(self, name: str) -> Path:
        return self.attempt_dir / name

    def ensure_exists(self) -> None:
        self.attempt_dir.mkdir(parents=True, exist_ok=True)

    def write_text(self, name: str, content: str, *, atomic: bool = False) -> Path:
        path = self.path(name)
        if atomic:
            _atomic_write(path, content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return path

    def append_text(self, name: str, content: str) -> Path:
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def write_json(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        atomic: bool = False,
    ) -> Path:
        return self.write_text(
            name,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            atomic=atomic,
        )
