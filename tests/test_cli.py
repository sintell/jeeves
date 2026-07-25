from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from jeeves_core.agent.types import AgentRequest, AgentResult
from jeeves_core.config import Config
from jeeves_core.reports import UsageTotals
from jeeves_core.runlog import LogWriter

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
JEEVES_SPEC = importlib.util.spec_from_file_location("jeeves", REPO_ROOT / "jeeves.py")
assert JEEVES_SPEC is not None
assert JEEVES_SPEC.loader is not None
jeeves = importlib.util.module_from_spec(JEEVES_SPEC)
sys.modules["jeeves"] = jeeves
JEEVES_SPEC.loader.exec_module(jeeves)
parse_args = jeeves.parse_args
run_iteration = jeeves.run_iteration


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


class FakeBackend:
    def __init__(
        self,
        output_file: Path,
        requests: list[tuple[Path, AgentRequest]],
        reports: list[str],
    ) -> None:
        self._output_file = output_file
        self._requests = requests
        self._reports = reports

    def run(self, request: AgentRequest) -> AgentResult:
        self._requests.append((self._output_file, request))
        return AgentResult(
            returncode=0,
            report=self._reports.pop(0),
            usage=UsageTotals(total_tokens=3),
            elapsed_seconds=0.25,
        )


def test_run_iteration_uses_backend_interface_for_implementation_and_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instruction_file = tmp_path / "instructions.md"
    instruction_file.write_text("/caveman\n", encoding="utf-8")
    issue_file = tmp_path / "011-issue.md"
    issue_text = "# Issue 11: Isolate OpenCode backend\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = Config(
        issues_file=issue_file,
        issues_dir=None,
        instruction_file=instruction_file,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[tuple[Path, AgentRequest]] = []
    reports = [
        "Implemented issue: Isolate OpenCode backend",
        "Reviewed issue: Isolate OpenCode backend",
    ]

    def backend_factory(output_file: Path) -> FakeBackend:
        return FakeBackend(output_file, requests, reports)

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            "http://127.0.0.1:1234",
            backend_factory,
            1,
            issue_file,
            issue_text,
        )

    assert [path.name for path, _ in requests] == [
        "opencode.output",
        "opencode.review.output",
    ]
    assert requests[0][1].report_prefixes == ("Implemented issue",)
    assert requests[1][1].report_prefixes == ("Reviewed issue",)
    assert requests[0][1].prompt.startswith("You are running one iteration")
    assert requests[1][1].prompt.startswith("/caveman-review")

    output = capsys.readouterr().out
    assert "Implemented issue: Isolate OpenCode backend" in output
    assert "Reviewed issue: Isolate OpenCode backend" in output
