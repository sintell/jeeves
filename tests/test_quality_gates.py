from __future__ import annotations

from pathlib import Path

from jeeves_core.execution.quality_gates import (
    build_quality_gate_summary,
    render_quality_gate_summary_markdown,
)


def _write_output(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_quality_gate_summary_stays_short_for_passing_command(tmp_path: Path) -> None:
    stdout_path = _write_output(tmp_path / "gate.stdout", "1 passed in 0.12s\n")
    stderr_path = _write_output(tmp_path / "gate.stderr", "")

    summary = build_quality_gate_summary(
        command="poetry run pytest",
        status="completed",
        exit_code=0,
        elapsed_seconds=0.12,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )

    assert summary["command"] == "poetry run pytest"
    assert summary["status"] == "completed"
    assert summary["exit_code"] == 0
    assert summary["stdout_size_bytes"] == stdout_path.stat().st_size
    assert summary["stderr_size_bytes"] == 0
    assert summary["diagnostic_excerpt_strategy"] == "success_tail"
    assert summary["diagnostic_excerpt_lines"] == ["1 passed in 0.12s"]
    assert summary["diagnostic_excerpt_truncated"] is False
    markdown = render_quality_gate_summary_markdown(summary)
    assert "1 passed in 0.12s" in markdown
    assert "stdout sampled with truncation" not in markdown


def test_quality_gate_summary_extracts_pytest_failure_lines(tmp_path: Path) -> None:
    stdout_path = _write_output(
        tmp_path / "gate.stdout",
        "\n".join(
            [
                "=" * 29 + " test session starts " + "=" * 28,
                "FAILED tests/test_app.py::test_add - AssertionError: assert 1 == 2",
                "E       AssertionError: assert 1 == 2",
                "=" * 27 + " short test summary info " + "=" * 27,
            ]
        )
        + "\n",
    )
    stderr_path = _write_output(tmp_path / "gate.stderr", "")

    summary = build_quality_gate_summary(
        command="poetry run pytest",
        status="failed",
        exit_code=1,
        elapsed_seconds=1.2,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )

    excerpt = summary["diagnostic_excerpt_lines"]
    assert summary["diagnostic_excerpt_strategy"] == "pytest"
    assert isinstance(excerpt, list)
    assert any("FAILED tests/test_app.py::test_add" in line for line in excerpt)
    assert any("AssertionError" in line for line in excerpt)


def test_quality_gate_summary_extracts_lint_or_typecheck_failure_lines(
    tmp_path: Path,
) -> None:
    stdout_path = _write_output(
        tmp_path / "gate.stdout",
        "src/app.py:12: error: Incompatible return value type "
        "(got \"int\", expected \"str\")\n"
        "Found 1 error in 1 file (checked 3 source files)\n",
    )
    stderr_path = _write_output(tmp_path / "gate.stderr", "")

    summary = build_quality_gate_summary(
        command="poetry run mypy",
        status="failed",
        exit_code=1,
        elapsed_seconds=0.8,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )

    assert summary["diagnostic_excerpt_strategy"] == "lint_or_typecheck"
    assert summary["diagnostic_excerpt_lines"] == [
        "src/app.py:12: error: Incompatible return value type "
        '(got "int", expected "str")',
        "Found 1 error in 1 file (checked 3 source files)",
    ]


def test_quality_gate_summary_truncates_large_output(tmp_path: Path) -> None:
    large_prefix = "noise line\n" * 6000
    large_suffix = "Traceback (most recent call last):\nValueError: boom\n"
    stdout_path = _write_output(tmp_path / "gate.stdout", large_prefix + large_suffix)
    stderr_path = _write_output(tmp_path / "gate.stderr", "")

    summary = build_quality_gate_summary(
        command="python failing.py",
        status="failed",
        exit_code=1,
        elapsed_seconds=2.4,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )

    excerpt = summary["diagnostic_excerpt_lines"]
    assert isinstance(excerpt, list)
    assert any("Traceback (most recent call last):" in line for line in excerpt)
    assert any("ValueError: boom" in line for line in excerpt)
    assert summary["diagnostic_excerpt_truncated"] is True
    assert summary["stdout_sample_truncated"] is True
