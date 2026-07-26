from __future__ import annotations

from pathlib import Path

from jeeves_core import terminal
from jeeves_core.runlog import LogWriter
from jeeves_core.terminal import (
    BOLD,
    MUTED,
    RESET,
    LiveMessageRenderer,
    strip_ansi,
    style,
    suppress_terminal_output,
    terminal_output_suppressed,
)


class FakeTTYStream:
    def __init__(self, name: str = "/dev/tty") -> None:
        self.name = name
        self.closed = False
        self.output: list[str] = []

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.output.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def test_style_and_strip_ansi(monkeypatch) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")

    rendered = style("title", BOLD, MUTED)

    assert rendered == f"{BOLD}{MUTED}title{RESET}"
    assert strip_ansi(rendered) == "title"


def test_live_message_renderer_falls_back_to_stdout_when_tty_missing(
    monkeypatch, capsys
) -> None:
    def raise_oserror(*args, **kwargs):
        raise OSError("no tty")

    monkeypatch.setattr(terminal, "open", raise_oserror, raising=False)

    renderer = LiveMessageRenderer()
    renderer.update("loading")
    renderer.update("loading")
    renderer.update("done")

    assert renderer.is_tty is False
    assert renderer.stream_name == "stdout"
    assert capsys.readouterr().out == "loading\ndone\n"


def test_live_message_renderer_prefers_dev_tty(monkeypatch) -> None:
    tty_stream = FakeTTYStream()

    def open_tty(path: str, mode: str, encoding: str, buffering: int):
        assert path == "/dev/tty"
        assert mode == "w"
        assert encoding == "utf-8"
        assert buffering == 1
        return tty_stream

    monkeypatch.setattr(terminal, "open", open_tty, raising=False)

    renderer = LiveMessageRenderer()

    assert renderer.is_tty is True
    assert renderer.stream_name == "/dev/tty"

    renderer.reset()

    assert tty_stream.closed is True


def test_live_message_renderer_stays_quiet_while_terminal_output_is_suppressed(
    monkeypatch, capsys
) -> None:
    tty_stream = FakeTTYStream()

    monkeypatch.setattr(
        terminal,
        "open",
        lambda *args, **kwargs: tty_stream,
        raising=False,
    )

    with suppress_terminal_output():
        assert terminal_output_suppressed() is True
        renderer = LiveMessageRenderer()
        renderer.update("hidden")
        renderer.reset()

    assert renderer.is_tty is False
    assert capsys.readouterr().out == ""
    assert tty_stream.output == []
    assert tty_stream.closed is False


def test_log_writer_preserves_existing_output_format(tmp_path: Path) -> None:
    log_path = tmp_path / "run.log"

    with LogWriter(log_path) as log:
        log.line("[raw] hello")
        log.block("text", "world")

    assert log_path.read_text(encoding="utf-8") == "[raw] hello\n[text]\nworld\n"
