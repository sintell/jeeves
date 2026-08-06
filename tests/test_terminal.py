from __future__ import annotations

import io
import sys
import threading
from pathlib import Path

from jeeves_core.core import terminal
from jeeves_core.core.terminal import (
    BOLD,
    MUTED,
    RESET,
    LiveMessageRenderer,
    capture_current_thread_output,
    strip_ansi,
    style,
    suppress_terminal_output,
    terminal_output_suppressed,
)
from jeeves_core.persistence.runlog import LogWriter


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


def test_capture_current_thread_output_keeps_uncaptured_threads_on_real_stream(
    monkeypatch,
) -> None:
    terminal._STDOUT_PROXY = None
    terminal._STDERR_PROXY = None
    terminal._THREAD_STREAM_PROXY_DEPTH = 0

    outer_stdout = io.StringIO()
    outer_stderr = io.StringIO()
    inner_stdout = io.StringIO()
    inner_stderr = io.StringIO()
    default_stdout = io.StringIO()
    default_stderr = io.StringIO()

    monkeypatch.setattr(sys, "stdout", default_stdout)
    monkeypatch.setattr(sys, "stderr", default_stderr)

    with capture_current_thread_output(outer_stdout, outer_stderr):
        print("outer stdout")
        print("outer stderr", file=sys.stderr)
        with capture_current_thread_output(inner_stdout, inner_stderr):
            print("inner stdout")
            print("inner stderr", file=sys.stderr)

            worker = threading.Thread(target=lambda: print("thread stdout"))
            err_worker = threading.Thread(
                target=lambda: print("thread stderr", file=sys.stderr)
            )
            worker.start()
            err_worker.start()
            worker.join()
            err_worker.join()

    assert outer_stdout.getvalue() == "outer stdout\n"
    assert outer_stderr.getvalue() == "outer stderr\n"
    assert inner_stdout.getvalue() == "inner stdout\n"
    assert inner_stderr.getvalue() == "inner stderr\n"
    assert default_stdout.getvalue() == "thread stdout\n"
    assert default_stderr.getvalue() == "thread stderr\n"
    assert sys.stdout is default_stdout
    assert sys.stderr is default_stderr


def test_capture_current_thread_output_restores_real_streams_after_cross_thread_overlap(
    monkeypatch,
) -> None:
    terminal._STDOUT_PROXY = None
    terminal._STDERR_PROXY = None
    terminal._THREAD_STREAM_PROXY_DEPTH = 0
    terminal._REAL_STDOUT = sys.stdout
    terminal._REAL_STDERR = sys.stderr

    default_stdout = io.StringIO()
    default_stderr = io.StringIO()
    first_stdout = io.StringIO()
    second_stdout = io.StringIO()
    first_entered = threading.Event()
    second_ready_to_exit = threading.Event()
    first_done = threading.Event()

    monkeypatch.setattr(sys, "stdout", default_stdout)
    monkeypatch.setattr(sys, "stderr", default_stderr)

    def first_worker() -> None:
        with capture_current_thread_output(first_stdout):
            first_entered.set()
            second_ready_to_exit.wait(timeout=1)
            print("first")
        first_done.set()

    def second_worker() -> None:
        first_entered.wait(timeout=1)
        with capture_current_thread_output(second_stdout):
            print("second")
        second_ready_to_exit.set()
        first_done.wait(timeout=1)

    first = threading.Thread(target=first_worker)
    second = threading.Thread(target=second_worker)
    first.start()
    second.start()
    first.join()
    second.join()

    print("after overlap")
    print("after overlap err", file=sys.stderr)

    assert first_stdout.getvalue() == "first\n"
    assert second_stdout.getvalue() == "second\n"
    assert default_stdout.getvalue() == "after overlap\n"
    assert default_stderr.getvalue() == "after overlap err\n"
    assert sys.stdout is default_stdout
    assert sys.stderr is default_stderr
