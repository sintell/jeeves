from __future__ import annotations

import shutil
import tempfile
from pathlib import Path


class RunArtifactLifecycle:
    def __init__(self, repository_root: Path, *, keep_temp: bool) -> None:
        self._keep_temp = keep_temp
        artifact_root = repository_root.resolve() / ".jeeves" / "runs"
        artifact_root.mkdir(parents=True, exist_ok=True)
        self._path = Path(tempfile.mkdtemp(prefix="run-", dir=artifact_root))
        self._manifest_created = False
        self._successful = False

    @property
    def path(self) -> Path:
        return self._path

    def mark_manifest_created(self) -> None:
        self._manifest_created = True

    def mark_successful(self) -> None:
        self._successful = True

    def __enter__(self) -> Path:
        return self._path

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback
        if not self._manifest_created or (self._successful and not self._keep_temp):
            shutil.rmtree(self._path, ignore_errors=True)


def make_temp_dir(repository_root: Path, keep_temp: bool) -> RunArtifactLifecycle:
    return RunArtifactLifecycle(repository_root, keep_temp=keep_temp)
