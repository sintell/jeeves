from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.stage_artifacts import StageArtifactStore
from jeeves_core.persistence.stage_usage_summary import (
    build_stage_usage_summary,
    render_stage_usage_summary_markdown,
)


def test_build_stage_usage_summary_tolerates_missing_tokens_and_malformed_lines(
    tmp_path: Path,
) -> None:
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path = tmp_path / "stage.output"
    output_path.write_text(
        "".join(
            (
                '{"type":"tool_use","part":{"type":"tool","tool":"grep","state":{"status":"completed","output":"match"}}}\n',
                '{"type":"step_finish","part":{"reason":"done"}}\n',
                'not json\n',
                '[]\n',
            )
        ),
        encoding="utf-8",
    )

    summary = build_stage_usage_summary(
        stage_name="implementation",
        prompt_path=prompt_path,
        output_path=output_path,
    )

    assert summary["total_steps"] == 1
    assert summary["total_tokens"] == 0
    assert summary["step_finish_without_tokens"] == 1
    assert summary["malformed_line_count"] == 2
    assert summary["tool_counts"] == {"grep": 1}
    markdown = render_stage_usage_summary_markdown(summary)
    assert (
        "Parser notes: 2 malformed raw line(s); "
        "1 step_finish event(s) missing tokens"
    ) in markdown


def test_record_stage_interrupted_writes_best_effort_usage_summary(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "146-issue.md"
    issue_file.write_text("# Issue 146: Usage diagnostics\n", encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Usage diagnostics",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-146",
        selected_commit="abc123",
    )
    store = StageArtifactStore.for_attempt(artifact_dir, 1, "implement")
    store.ensure_exists()
    input_path = store.write_json("input.json", {"stage_name": "implementation"})
    prompt_path = store.write_text("iteration-001-implement.prompt.md", "prompt")
    output_path = store.write_text(
        "iteration-001-implement.output",
        "".join(
            (
                '{"type":"tool_use","part":{"type":"tool","tool":"read","state":{"status":"completed","output":"abcdefghij"}}}\n',
                '{"type":"step_finish","part":{"reason":"tool-calls","tokens":{"input":3,"output":2,"reasoning":1,"total":6,"cache":{"write":0,"read":4}}}}\n',
                '{"type":"tool_use","part":{"type":"tool","tool":"bash"',
            )
        ),
    )
    recovery_path = store.write_text("recovery.md", "recovery")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        stage_kind="model",
        attempt_dir=store.attempt_dir,
        artifacts={
            "input": input_path,
            "prompt": prompt_path,
            "output": output_path,
            "recovery": recovery_path,
        },
    )

    manifest.record_stage_interrupted(
        issue_index,
        stage_name="implementation",
        failure_message="interrupted during implementation",
    )

    stage_entry = cast(
        list[dict[str, object]], manifest.selected_issues[issue_index]["stages"]
    )[0]
    artifacts = stage_entry["artifacts"]
    assert isinstance(artifacts, dict)
    json_path = artifact_dir / str(artifacts["usage_summary_json"])
    markdown_path = artifact_dir / str(artifacts["usage_summary_md"])
    recovery_json_path = artifact_dir / str(artifacts["recovery_summary_json"])
    recovery_markdown_path = artifact_dir / str(artifacts["recovery_summary_md"])
    summary = json.loads(json_path.read_text(encoding="utf-8"))
    recovery_summary = json.loads(recovery_json_path.read_text(encoding="utf-8"))
    assert summary["total_steps"] == 1
    assert summary["total_tokens"] == 6
    assert summary["largest_tool_output_source"] == "read"
    assert summary["malformed_line_count"] == 1
    assert markdown_path.exists()
    assert recovery_summary["status"] == "interrupted"
    assert recovery_summary["attempt_number"] == 1
    assert recovery_summary["stage_name"] == "implementation"
    assert recovery_summary["largest_tool_output_source"] == "read"
    assert recovery_markdown_path.exists()


def test_record_stage_finish_writes_recovery_summary_for_completed_and_failed_attempts(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "150-issue.md"
    issue_file.write_text("# Issue 150: Recovery summaries\n", encoding="utf-8")
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(artifact_dir, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Recovery summaries",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-150",
        selected_commit="abc123",
    )

    implementation_store = StageArtifactStore.for_attempt(artifact_dir, 1, "implement")
    implementation_store.ensure_exists()
    implementation_input = implementation_store.write_json(
        "input.json", {"stage_name": "implementation"}
    )
    implementation_prompt = implementation_store.write_text(
        "iteration-001-implement.prompt.md", "prompt"
    )
    implementation_output = implementation_store.write_text(
        "iteration-001-implement.output",
        "".join(
            (
                '{"type":"tool_use","part":{"type":"tool","tool":"read","title":"summary","state":{"status":"completed","output":"abcdefghij"}}}\n',
                '{"type":"step_finish","part":{"reason":"done","tokens":{"input":5,"output":7,"reasoning":3,"total":15,"cache":{"write":0,"read":2}}}}\n',
            )
        ),
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        stage_kind="model",
        attempt_dir=implementation_store.attempt_dir,
        artifacts={
            "input": implementation_input,
            "prompt": implementation_prompt,
            "output": implementation_output,
        },
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text="Implemented issue: Recovery summaries",
        parsed_report=None,
        usage=None,
        elapsed_seconds=0.5,
    )

    gate_summary_json = implementation_store.write_json(
        "gate-01-summary.json", {"ok": True}
    )
    gate_summary_md = implementation_store.write_text("gate-01-summary.md", "# gate\n")
    gate_stdout = implementation_store.write_text("gate-01.stdout", "stdout\n")
    gate_stderr = implementation_store.write_text("gate-01.stderr", "stderr\n")
    manifest.record_quality_gate_result(
        issue_index,
        cycle_number=1,
        command="poetry run pytest",
        stdout_path=gate_stdout,
        stderr_path=gate_stderr,
        summary_json_path=gate_summary_json,
        summary_markdown_path=gate_summary_md,
        exit_code=1,
        elapsed_seconds=1.2,
        status="failed",
    )

    review_store = StageArtifactStore.for_attempt(artifact_dir, 1, "review")
    review_store.ensure_exists()
    review_input = review_store.write_json("input.json", {"stage_name": "review"})
    review_prompt = review_store.write_text("iteration-001-review.prompt.md", "prompt")
    review_output = review_store.write_text(
        "iteration-001-review.output",
        "".join(
            (
                "{\"type\":\"tool_use\",\"part\":{\"type\":\"tool\","
                "\"tool\":\"bash\",\"state\":{\"status\":\"failed\","
                "\"input\":{\"command\":\"poetry run pytest\"}}}}\n",
                '{"type":"step_finish","part":{"reason":"done","tokens":{"input":2,"output":4,"reasoning":1,"total":7,"cache":{"write":0,"read":0}}}}\n',
            )
        ),
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        stage_kind="model",
        attempt_dir=review_store.attempt_dir,
        artifacts={
            "input": review_input,
            "prompt": review_prompt,
            "output": review_output,
        },
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="failed",
        returncode=1,
        final_report_text="Reviewed issue: Recovery summaries",
        parsed_report=None,
        usage=None,
        elapsed_seconds=0.7,
        failure_category="validation_failed",
        failure_message="review failed",
    )

    stages = cast(
        list[dict[str, object]], manifest.selected_issues[issue_index]["stages"]
    )
    implementation_artifacts = cast(dict[str, str], stages[0]["artifacts"])
    implementation_summary = json.loads(
        (artifact_dir / implementation_artifacts["recovery_summary_json"]).read_text(
            encoding="utf-8"
        )
    )
    assert implementation_artifacts["output"].endswith("iteration-001-implement.output")
    assert implementation_summary["status"] == "completed"
    assert implementation_summary["attempt_number"] == 1
    assert implementation_summary["stage_name"] == "implementation"
    assert (
        implementation_summary["final_report_text"]
        == "Implemented issue: Recovery summaries"
    )
    assert implementation_summary["token_usage"]["total_tokens"] == 15
    assert implementation_summary["top_tool_output_contributors"][0]["tool"] == "read"
    assert implementation_summary["quality_gate_summaries"][0][
        "summary_markdown_path"
    ].endswith("gate-01-summary.md")

    review_artifacts = cast(dict[str, str], stages[1]["artifacts"])
    review_summary = json.loads(
        (artifact_dir / review_artifacts["recovery_summary_json"]).read_text(
            encoding="utf-8"
        )
    )
    assert review_artifacts["output"].endswith("iteration-001-review.output")
    assert review_summary["status"] == "failed"
    assert review_summary["attempt_number"] == 1
    assert review_summary["stage_name"] == "review"
    assert review_summary["notable_failures"][0]["kind"] == "stage_failure"
    assert review_summary["notable_failures"][1] == {
        "status": "failed",
        "tool": "bash",
        "title": "poetry run pytest",
    }
