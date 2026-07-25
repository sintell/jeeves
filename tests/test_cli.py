from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_help_output() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, str(repo_root / "jeeves.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Run opencode against incomplete issues" in result.stdout
