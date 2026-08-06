from __future__ import annotations

from typing import cast

from jeeves_core.core.config_schema import DisplayMode

VALID_DISPLAY_MODES = frozenset(("auto", "plain", "tui"))


def validate_display_mode(display_mode: str) -> DisplayMode:
    if display_mode not in VALID_DISPLAY_MODES:
        expected = ", ".join(sorted(VALID_DISPLAY_MODES))
        raise ValueError(
            f"display_mode must be one of {expected}; got {display_mode!r}"
        )
    return cast(DisplayMode, display_mode)
