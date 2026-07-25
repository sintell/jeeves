from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Iterator
from pathlib import Path


@contextlib.contextmanager
def make_temp_dir(keep_temp: bool) -> Iterator[Path]:
    if keep_temp:
        yield Path(tempfile.mkdtemp(prefix="jeeves."))
        return

    with tempfile.TemporaryDirectory(prefix="jeeves.") as tmp_dir_name:
        yield Path(tmp_dir_name)
