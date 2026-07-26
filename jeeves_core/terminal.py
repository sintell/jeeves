from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
import threading
from contextlib import contextmanager

BOLD = "\033[1m"
MUTED = "\033[90m"
RESET = "\033[0m"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TERMINAL_OUTPUT_STATE = threading.local()


def terminal_output_suppressed() -> bool:
    return bool(getattr(_TERMINAL_OUTPUT_STATE, "suppressed", False))


@contextmanager
def suppress_terminal_output():
    previous = terminal_output_suppressed()
    _TERMINAL_OUTPUT_STATE.suppressed = True
    try:
        yield
    finally:
        _TERMINAL_OUTPUT_STATE.suppressed = previous


def color_enabled() -> bool:
    return "NO_COLOR" not in os.environ and (
        sys.stdout.isatty() or "FORCE_COLOR" in os.environ
    )


def style(text: str, *codes: str) -> str:
    if not codes or not color_enabled():
        return text
    return f"{''.join(codes)}{text}{RESET}"


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


class LiveMessageRenderer:
    def __init__(self) -> None:
        self._suppressed = terminal_output_suppressed()
        self._stream = sys.stdout
        self._fallback_printed_message = ""
        if not self._suppressed:
            try:
                tty_stream = open("/dev/tty", "w", encoding="utf-8", buffering=1)
            except OSError:
                tty_stream = None

            if tty_stream is not None and tty_stream.isatty():
                self._stream = tty_stream

        self._isatty = self._stream.isatty()
        self._lock = threading.Lock()
        self._last_lines: list[str] = []
        self._message = ""
        self._spinner_frames = ["|", "/", "-", "\\"]
        self._spinner_index = 0
        self._stop_spinner = threading.Event()
        self._spinner_thread: threading.Thread | None = None

    def _wrap_lines(self, message: str) -> list[str]:
        width = max(shutil.get_terminal_size(fallback=(80, 24)).columns - 1, 20)
        wrapped: list[str] = []

        for source_line in message.splitlines() or [""]:
            chunks = textwrap.wrap(
                source_line,
                width=width,
                replace_whitespace=False,
                drop_whitespace=False,
                break_long_words=False,
                break_on_hyphens=False,
            )
            wrapped.extend(chunks or [""])

        return wrapped

    def _clear_locked(self) -> None:
        if not self._isatty or not self._last_lines:
            return

        for index in range(len(self._last_lines)):
            self._stream.write("\r\x1b[2K")
            if index < len(self._last_lines) - 1:
                self._stream.write("\x1b[1A")

        self._stream.flush()
        self._last_lines = []

    def _render_locked(self) -> None:
        if not self._isatty or not self._message:
            return

        lines = self._wrap_lines(self._message)
        spinner = self._spinner_frames[self._spinner_index]
        lines.append(spinner)
        if lines == self._last_lines:
            return

        self._clear_locked()
        self._stream.write("\n".join(lines))
        self._stream.flush()
        self._last_lines = lines

    def _spin(self) -> None:
        while not self._stop_spinner.wait(0.1):
            with self._lock:
                self._spinner_index = (self._spinner_index + 1) % len(
                    self._spinner_frames
                )
                self._render_locked()

    def start(self) -> None:
        if not self._isatty or self._spinner_thread is not None:
            return

        self._spinner_thread = threading.Thread(target=self._spin, daemon=True)
        self._spinner_thread.start()

    def __enter__(self) -> LiveMessageRenderer:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.reset()

    def update(self, message: str) -> None:
        if self._suppressed:
            self._message = message
            return

        if not self._isatty:
            if message != self._fallback_printed_message:
                print(message)
                self._fallback_printed_message = message
            self._message = message
            return

        with self._lock:
            self._message = message
            self._spinner_index = 0
            self._render_locked()

    def reset(self) -> None:
        self._stop_spinner.set()
        if self._spinner_thread is not None:
            self._spinner_thread.join()
            self._spinner_thread = None

        with self._lock:
            self._clear_locked()

        if self._stream is not sys.stdout:
            self._stream.close()

    @property
    def is_tty(self) -> bool:
        return self._isatty

    @property
    def stream_name(self) -> str:
        if self._stream is sys.stdout:
            return "stdout"
        return self._stream.name
