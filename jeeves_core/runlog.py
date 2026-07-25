from __future__ import annotations

from pathlib import Path
from typing import TextIO


class LogWriter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: TextIO | None = None

    def __enter__(self) -> LogWriter:
        self._handle = self.path.open("a", encoding="utf-8")
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def line(self, line: str) -> None:
        if self._handle is None:
            raise RuntimeError("log writer is not open")
        self._handle.write(f"{line}\n")
        self._handle.flush()

    def block(self, label: str, block: str) -> None:
        if self._handle is None:
            raise RuntimeError("log writer is not open")
        self._handle.write(f"[{label}]\n{block}\n")
        self._handle.flush()
