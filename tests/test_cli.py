from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
JEEVES_SPEC = importlib.util.spec_from_file_location("jeeves", REPO_ROOT / "jeeves.py")
assert JEEVES_SPEC is not None
assert JEEVES_SPEC.loader is not None
jeeves = importlib.util.module_from_spec(JEEVES_SPEC)
sys.modules["jeeves"] = jeeves
JEEVES_SPEC.loader.exec_module(jeeves)
parse_args = jeeves.parse_args


def test_help_output() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "jeeves.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Run opencode against incomplete issues" in result.stdout


def test_parse_args_supports_legacy_positional_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")

    config = parse_args(["docs/issues.md", "instructions.md", "3"])

    assert config.issues_file == Path("docs/issues.md")
    assert config.issues_dir is None
    assert config.instruction_file == Path("instructions.md")
    assert config.iterations == 3
    assert config.model == "openai/gpt-5.4"
    assert config.debug is False
    assert config.keep_temp is False


def test_parse_args_supports_issues_file_flag_form() -> None:
    config = parse_args(["--issues-file", "docs/issues.md", "instructions.md", "2"])

    assert config.issues_file == Path("docs/issues.md")
    assert config.issues_dir is None
    assert config.instruction_file == Path("instructions.md")
    assert config.iterations == 2


def test_parse_args_supports_issues_dir_flag_form() -> None:
    config = parse_args(["--issues-dir", "docs/issues", "instructions.md", "4"])

    assert config.issues_file is None
    assert config.issues_dir == Path("docs/issues")
    assert config.instruction_file == Path("instructions.md")
    assert config.iterations == 4


def test_parse_args_supports_optional_flags_and_model() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--model",
            "test-model",
            "--debug",
            "--keep-temp",
            "instructions.md",
            "5",
        ]
    )

    assert config.model == "test-model"
    assert config.debug is True
    assert config.keep_temp is True


@pytest.mark.parametrize("iterations", ["0", "-1", "nope"])
def test_parse_args_rejects_invalid_iterations(
    iterations: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["docs/issues.md", "instructions.md", iterations])

    assert excinfo.value.code == 2
    assert "argument ITERATIONS: must be a positive integer" in capsys.readouterr().err
