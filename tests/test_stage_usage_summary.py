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
    summary = json.loads(json_path.read_text(encoding="utf-8"))
    assert summary["total_steps"] == 1
    assert summary["total_tokens"] == 6
    assert summary["largest_tool_output_source"] == "read"
    assert summary["malformed_line_count"] == 1
    assert markdown_path.exists()
