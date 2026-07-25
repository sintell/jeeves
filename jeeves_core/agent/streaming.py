from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path


def stream_process_output(
    input_fd: int,
    on_line: Callable[[str], None],
    output_file: Path,
) -> None:
    pending = ""

    with output_file.open("w", encoding="utf-8") as stream_log:
        while True:
            try:
                chunk = os.read(input_fd, 4096)
            except OSError:
                break

            if not chunk:
                break

            pending += chunk.decode("utf-8", errors="replace")

            while True:
                newline_index = pending.find("\n")
                if newline_index < 0:
                    break

                line = pending[: newline_index + 1]
                stream_log.write(line)
                stream_log.flush()
                on_line(line)
                pending = pending[newline_index + 1 :]

        if pending:
            stream_log.write(pending)
            stream_log.flush()
            on_line(pending)
