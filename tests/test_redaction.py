from __future__ import annotations

import json
from pathlib import Path

from jeeves_core.core.redaction import build_redactor
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def test_redactor_redacts_common_secrets_but_keeps_commits_and_issues() -> None:
    text = "\n".join(
        [
            "Authorization: Bearer abcdef1234567890TOKEN",
            "X-Api-Key: very-secret-key",
            "OPENAI_API_KEY=sk-secretSecret12345",
            "DATABASE_PASSWORD=hunter2",
            "MY_OPENAI_API_KEY=sk-prefixedSecret12345",
            "password = hunter2",
            "GitHub token: ghp_1234567890abcdef1234567890abcd",
            "Commit: 0123456789abcdef0123456789abcdef01234567",
            "Issue 32 still open",
        ]
    )

    redacted = build_redactor().redact(text)

    assert "abcdef1234567890TOKEN" not in redacted
    assert "very-secret-key" not in redacted
    assert "sk-secretSecret12345" not in redacted
    assert "sk-prefixedSecret12345" not in redacted
    assert "hunter2" not in redacted
    assert "ghp_1234567890abcdef1234567890abcd" not in redacted
    assert "Authorization: Bearer [REDACTED]" in redacted
    assert "X-Api-Key: [REDACTED]" in redacted
    assert "OPENAI_API_KEY=[REDACTED]" in redacted
    assert "DATABASE_PASSWORD=[REDACTED]" in redacted
    assert "MY_OPENAI_API_KEY=[REDACTED]" in redacted
    assert "password = [REDACTED]" in redacted
    assert "GitHub token: [REDACTED]" in redacted
    assert "Commit: 0123456789abcdef0123456789abcdef01234567" in redacted
    assert "Issue 32 still open" in redacted


def test_redactor_redacts_multiline_private_keys() -> None:
    text = """-----BEGIN PRIVATE KEY-----
line-one
line-two
-----END PRIVATE KEY-----
"""

    redacted = build_redactor().redact(text)

    assert redacted == "[REDACTED PRIVATE KEY]\n"


def test_log_writer_redacts_normalized_log_output(tmp_path: Path) -> None:
    log_path = tmp_path / "jeeves.log"

    with LogWriter(log_path) as log:
        log.line("Authorization: Bearer token-value")
        log.block("text", "password=hunter2")

    assert log_path.read_text(encoding="utf-8") == (
        "Authorization: Bearer [REDACTED]\n[text]\npassword=[REDACTED]\n"
    )


def test_run_manifest_redacts_sensitive_text_fields_and_custom_patterns(
    tmp_path: Path,
) -> None:
    redactor = build_redactor((r"TOPSECRET-\d+",))
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=["TOPSECRET-42"],
        redactor=redactor,
    )

    initial_data = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert initial_data["command_line_inputs"] == ["[REDACTED]"]

    issue_index = manifest.record_issue_selection(
        issue_file=tmp_path / "docs" / "issues" / "032.md",
        issue_title="Secrets redaction",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-32-redaction",
        selected_commit="0123456789abcdef0123456789abcdef01234567",
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=tmp_path / "iteration-001-implement.prompt.md",
        raw_output=tmp_path / "iteration-001-implement.output",
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=(
            "Implemented issue: Secrets redaction\n"
            "Assumptions: password=hunter2\n"
            "Follow-up: Bearer abcdef1234567890TOKEN"
        ),
        parsed_report=None,
        usage=None,
        elapsed_seconds=0.1,
    )
    manifest.record_postcondition_result(
        issue_index,
        stage_name="implementation",
        status="passed",
        category="note",
        message="custom marker TOPSECRET-42",
    )

    data = json.loads(manifest.path.read_text(encoding="utf-8"))

    assert data["command_line_inputs"] == ["[REDACTED]"]
    assert "hunter2" not in data["selected_issues"][0]["stages"][0]["final_report_text"]
    assert (
        data["selected_issues"][0]["stages"][0]["final_report_text"]
        == "Implemented issue: Secrets redaction\n"
        "Assumptions: password=[REDACTED]\n"
        "Follow-up: Bearer [REDACTED]"
    )
    assert data["selected_issues"][0]["postconditions"][0]["message"] == (
        "custom marker [REDACTED]"
    )
