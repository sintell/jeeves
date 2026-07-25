from __future__ import annotations

import sys
from typing import NoReturn


def die(message: str) -> NoReturn:
    print(f"jeeves: {message}", file=sys.stderr)
    raise SystemExit(1)
