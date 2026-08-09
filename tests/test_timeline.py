from __future__ import annotations

import json
from pathlib import Path

from jeeves_core.core.redaction import build_redactor
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.agent.events import process_opencode_output_line
from jeeves_core.issues.identity import IssueProviderRef, issue_identity_key
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter


def read_timeline(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def make_provider_ref() -> IssueProviderRef:
    return IssueProviderRef(
        provider_name="github",
        provider_source="antki/jeeves",
        native_issue_id="33",
        stable_key="antki/jeeves#33",
        display_ref="github:antki/jeeves#33",
    )


def test_run_manifest_records_timeline_path_and_redacted_jsonl_events(
    tmp_path: Path,
) -> None:
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[],
        redactor=build_redactor((r"TOPSECRET-\d+",)),
    )
    issue_ref = make_provider_ref()
    issue_index = manifest.record_issue_selection(
        issue_file=tmp_path / "docs" / "issues" / "033.md",
        issue_title="Add event timeline output",
        issue_ref=issue_ref,
        source_url=(
            "https://token-123@github.example/antki/jeeves/issues/33?token=abc123"
        ),
        iteration_number=3,
        initial_state="selected",
        selected_branch="issue-33-event-timeline",
        selected_commit="0123456789abcdef0123456789abcdef01234567",
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        selected_model="openai/o3",
        prompt_snapshot=tmp_path / "iteration-003-implement.prompt.md",
        raw_output=tmp_path / "iteration-003-implement.output",
    )
    manifest.record_quality_gate_result(
        issue_index,
        command="poetry run pytest",
        stdout_path=tmp_path / "iteration-003-quality-gate-01.stdout",
        stderr_path=tmp_path / "iteration-003-quality-gate-01.stderr",
        exit_code=0,
        elapsed_seconds=1.25,
        status="completed",
    )
    manifest.record_postcondition_result(
        issue_index,
        stage_name="implementation",
        status="passed",
        category="note",
        message="timeline payload line 1\nAuthorization: Bearer token\nTOPSECRET-42",
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text="Implemented issue: Add event timeline output",
        parsed_report=None,
        usage=UsageTotals(input_tokens=3, output_tokens=5, total_tokens=8),
        elapsed_seconds=2.5,
    )
    manifest.record_issue_failure(
        issue_index,
        failure_category="validation_failed",
        failure_message="Authorization: Bearer token",
    )

    manifest_data = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert manifest_data["timeline_path"] == "event-timeline.jsonl"
    issue_entry = manifest_data["selected_issues"][0]
    assert issue_entry["issue_id"] == issue_identity_key(
        tmp_path / "docs" / "issues" / "033.md",
        "Add event timeline output",
        issue_ref=issue_ref,
    )
    assert issue_entry["provider_ref"] == {
        "provider_name": "github",
        "provider_source": "antki/jeeves",
        "native_issue_id": "33",
        "stable_key": "antki/jeeves#33",
        "display_ref": "github:antki/jeeves#33",
    }
    assert issue_entry["display_ref"] == "github:antki/jeeves#33"
    assert (
        issue_entry["source_url"]
        == "https://[REDACTED]@github.example/antki/jeeves/issues/33?token=[REDACTED]"
    )
    assert [entry["machine_status"] for entry in issue_entry["status_history"]] == [
        "selected"
    ]

    timeline = read_timeline(tmp_path / "event-timeline.jsonl")

    assert [event["event_type"] for event in timeline] == [
        "issue_selected",
        "stage_start",
        "artifact",
        "artifact",
        "artifact",
        "validation",
        "artifact",
        "artifact",
        "artifact",
        "artifact",
        "validation",
        "artifact",
        "artifact",
        "artifact",
        "artifact",
        "stage_finish",
        "failure",
    ]
    assert all(
        {
            "timestamp",
            "run_id",
            "iteration_number",
            "issue_title",
            "stage_name",
            "event_type",
            "payload",
        }.issubset(event)
        for event in timeline
    )
    assert timeline[0]["payload"] == {
        "issue_id": issue_entry["issue_id"],
        "issue_file": "docs/issues/033.md",
        "issue_provider_type": "local",
        "issue_source_ref": None,
        "original_issue_file": None,
        "execution_issue_file": "docs/issues/033.md",
        "provider_ref": issue_entry["provider_ref"],
        "display_ref": "github:antki/jeeves#33",
        "source_url": "https://[REDACTED]@github.example/antki/jeeves/issues/33?token=[REDACTED]",
        "selected_branch": "issue-33-event-timeline",
        "selected_commit": "0123456789abcdef0123456789abcdef01234567",
        "git_safety_enforced": True,
        "base_branch": None,
        "base_commit": None,
        "base_worktree_status": [],
        "issue_lock_path": None,
        "worktree_branch": None,
        "worktree_path": None,
    }
    assert timeline[1]["stage_name"] == "implementation"
    assert timeline[1]["payload"] == {
        "stage_kind": "model",
        "attempt_number": 1,
        "attempt_dir": ".",
        "artifacts": {
            "input": "input.json",
            "prompt": "iteration-003-implement.prompt.md",
            "output": "iteration-003-implement.output",
        },
        "cycle_number": 1,
        "selected_model": "openai/o3",
    }
    assert timeline[2]["payload"] == {
        "artifact_type": "input",
        "path": "input.json",
    }
    assert timeline[3]["payload"] == {
        "artifact_type": "prompt",
        "path": "iteration-003-implement.prompt.md",
    }
    assert timeline[4]["payload"] == {
        "artifact_type": "output",
        "path": "iteration-003-implement.output",
    }
    assert timeline[5]["payload"] == {
        "validator": "quality_gate",
        "cycle_number": 1,
        "command": "poetry run pytest",
        "stdout_path": "iteration-003-quality-gate-01.stdout",
        "stderr_path": "iteration-003-quality-gate-01.stderr",
        "exit_code": 0,
        "elapsed_time_seconds": 1.25,
        "status": "completed",
    }
    assert timeline[6]["payload"] == {
        "artifact_type": "quality_gate_stdout",
        "path": "iteration-003-quality-gate-01.stdout",
    }
    assert timeline[7]["payload"] == {
        "artifact_type": "quality_gate_stderr",
        "path": "iteration-003-quality-gate-01.stderr",
    }
    assert timeline[8]["payload"] == {
        "artifact_type": "recovery_summary_json",
        "path": "recovery-summary.json",
    }
    assert timeline[9]["payload"] == {
        "artifact_type": "recovery_summary_md",
        "path": "recovery-summary.md",
    }
    assert timeline[10]["payload"] == {
        "validator": "postcondition",
        "status": "passed",
        "category": "note",
        "message": (
            "timeline payload line 1\nAuthorization: Bearer [REDACTED]\n[REDACTED]"
        ),
    }
    assert timeline[11]["payload"] == {
        "artifact_type": "final_report",
        "path": "final-report.txt",
    }
    assert timeline[12]["payload"] == {
        "artifact_type": "result",
        "path": "result.json",
    }
    assert timeline[13]["payload"] == {
        "artifact_type": "usage_summary_json",
        "path": "usage-summary.json",
    }
    assert timeline[14]["payload"] == {
        "artifact_type": "usage_summary_md",
        "path": "usage-summary.md",
    }
    assert timeline[15]["payload"] == {
        "status": "completed",
        "returncode": 0,
        "elapsed_time_seconds": 2.5,
        "failure_category": None,
        "failure_message": None,
        "token_usage": {
            "input_tokens": 3,
            "output_tokens": 5,
            "reasoning_tokens": 0,
            "total_tokens": 8,
            "cache_write_tokens": 0,
            "cache_read_tokens": 0,
        },
    }
    assert timeline[16]["payload"] == {
        "scope": "issue",
        "failure_category": "validation_failed",
        "failure_message": "Authorization: Bearer [REDACTED]",
    }


def test_record_stage_finish_emits_stage_failure_event_for_failed_stage(
    tmp_path: Path,
) -> None:
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[],
    )
    issue_index = manifest.record_issue_selection(
        issue_file=tmp_path / "docs" / "issues" / "033.md",
        issue_title="Add event timeline output",
        iteration_number=3,
        initial_state="selected",
        selected_branch="issue-33-event-timeline",
        selected_commit="0123456789abcdef0123456789abcdef01234567",
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        selected_model="openai/gpt-5.4",
        prompt_snapshot=tmp_path / "iteration-003-review.prompt.md",
        raw_output=tmp_path / "iteration-003-review.output",
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="failed",
        returncode=1,
        final_report_text=None,
        parsed_report=None,
        usage=None,
        elapsed_seconds=4.0,
        failure_category="review_failed",
        failure_message="review checklist failed",
    )

    timeline = read_timeline(tmp_path / "event-timeline.jsonl")

    assert timeline[-2]["event_type"] == "stage_finish"
    assert timeline[-1] == {
        "timestamp": timeline[-1]["timestamp"],
        "run_id": timeline[-1]["run_id"],
        "iteration_number": 3,
        "issue_title": "Add event timeline output",
        "stage_name": "review",
        "event_type": "failure",
        "payload": {
            "scope": "stage",
            "failure_category": "review_failed",
            "failure_message": "review checklist failed",
            "status": "failed",
            "returncode": 1,
        },
    }


def test_record_review_skipped_uses_quality_gates_stage_when_requested(
    tmp_path: Path,
) -> None:
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[],
    )
    issue_index = manifest.record_issue_selection(
        issue_file=tmp_path / "docs" / "issues" / "126.md",
        issue_title="Promote quality gates to pipeline stage",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-126-quality-gates-stage",
        selected_commit="0123456789abcdef0123456789abcdef01234567",
    )

    manifest.record_review_skipped(
        issue_index,
        reason=(
            "review skipped after implementation commit because quality gates passed"
        ),
        implementation_commit="abc123",
        stage_name="quality_gates",
    )

    timeline = read_timeline(tmp_path / "event-timeline.jsonl")

    assert timeline[-1] == {
        "timestamp": timeline[-1]["timestamp"],
        "run_id": timeline[-1]["run_id"],
        "iteration_number": 1,
        "issue_title": "Promote quality gates to pipeline stage",
        "stage_name": "quality_gates",
        "event_type": "review_skipped",
        "payload": {
            "reason": (
                "review skipped after implementation commit because quality gates "
                "passed"
            ),
            "implementation_commit": "abc123",
        },
    }


def test_process_opencode_output_line_records_assistant_tool_and_token_timeline_events(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "jeeves.log"
    usage = UsageTotals()
    events: list[tuple[str, dict[str, object]]] = []

    with LogWriter(log_path) as log:
        process_opencode_output_line(
            '{"type":"text","part":{"type":"text","text":"line one\\nline two"}}\n',
            log,
            usage,
            ("Implemented issue",),
            lambda event_type, payload: events.append((event_type, payload)),
        )
        process_opencode_output_line(
            (
                '{"type":"tool_use","part":{"type":"tool_use",'
                '"tool":"bash","title":"Run tests",'
                '"state":{"status":"completed"}}}\n'
            ),
            log,
            usage,
            ("Implemented issue",),
            lambda event_type, payload: events.append((event_type, payload)),
        )
        process_opencode_output_line(
            '{"type":"step_finish","part":{"reason":"done","tokens":{"input":11,"output":7,"reasoning":5,"total":23,"cache":{"write":3,"read":2}}}}\n',
            log,
            usage,
            ("Implemented issue",),
            lambda event_type, payload: events.append((event_type, payload)),
        )

    assert events == [
        (
            "assistant_text",
            {"summary": "line one", "line_count": 2, "text_length": 17},
        ),
        (
            "tool_use",
            {"tool": "bash", "title": "Run tests", "status": "completed"},
        ),
        (
            "token_usage",
            {
                "reason": "done",
                "input_tokens": 11,
                "output_tokens": 7,
                "reasoning_tokens": 5,
                "total_tokens": 23,
                "cache_write_tokens": 3,
                "cache_read_tokens": 2,
            },
        ),
    ]
    assert usage.total_tokens == 23


def test_process_opencode_output_line_keeps_todowrite_payload_in_timeline(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "jeeves.log"
    usage = UsageTotals()
    events: list[tuple[str, dict[str, object]]] = []

    with LogWriter(log_path) as log:
        process_opencode_output_line(
            (
                '{"type":"tool_use","part":{"type":"tool_use",'
                '"tool":"todowrite","state":{"status":"completed"},'
                '"input":{"todos":[{"content":"Do work",'
                '"status":"in_progress","priority":"high"}]}}}\n'
            ),
            log,
            usage,
            ("Implemented issue",),
            lambda event_type, payload: events.append((event_type, payload)),
        )

    assert events == [
        (
            "tool_use",
            {
                "tool": "todowrite",
                "title": None,
                "status": "completed",
                "todos": [
                    {
                        "content": "Do work",
                        "status": "in_progress",
                        "priority": "high",
                    }
                ],
            },
        )
    ]
