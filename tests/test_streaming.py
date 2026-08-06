import os
from pathlib import Path

from jeeves_core.execution.agent.streaming import stream_process_output


def write_chunks(write_fd: int, *chunks: bytes) -> None:
    try:
        for chunk in chunks:
            os.write(write_fd, chunk)
    finally:
        os.close(write_fd)


def collect_stream(chunks: list[bytes], output_file: Path) -> list[str]:
    read_fd, write_fd = os.pipe()
    lines: list[str] = []

    write_chunks(write_fd, *chunks)
    try:
        stream_process_output(read_fd, lines.append, output_file)
    finally:
        os.close(read_fd)

    return lines


def test_stream_process_output_combines_lines_split_across_chunks(
    tmp_path: Path,
) -> None:
    output_file = tmp_path / "stream.log"

    lines = collect_stream([b"hello", b" world\nnext", b" line\n"], output_file)

    assert lines == ["hello world\n", "next line\n"]
    assert output_file.read_text(encoding="utf-8") == "hello world\nnext line\n"


def test_stream_process_output_emits_final_pending_line_without_newline(
    tmp_path: Path,
) -> None:
    output_file = tmp_path / "stream.log"

    lines = collect_stream([b"first line\nsecond line"], output_file)

    assert lines == ["first line\n", "second line"]
    assert output_file.read_text(encoding="utf-8") == "first line\nsecond line"


def test_stream_process_output_writes_raw_output_file(tmp_path: Path) -> None:
    output_file = tmp_path / "stream.log"

    collect_stream([b"alpha\n", b"beta", b"\ngamma"], output_file)

    assert output_file.read_text(encoding="utf-8") == "alpha\nbeta\ngamma"
