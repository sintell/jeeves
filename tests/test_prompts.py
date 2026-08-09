from __future__ import annotations

from pathlib import Path

from jeeves_core.execution.issue_work import IssueWorkContext, local_issue_work_context
from jeeves_core.execution.prompts import (
    IMPLEMENTATION_REPORT_PREFIXES,
    REVIEW_REPORT_PREFIXES,
    build_prompt,
    build_review_prompt,
)
from jeeves_core.execution.stages import StageArtifactReference, StageRecoveryContext


def test_build_prompt_includes_instruction_text_issue_path_section_and_report_contract(
    tmp_path: Path,
) -> None:
    instructions = "Line one\nImplemented issue: <selected issue title>\n"
    issue_file = tmp_path / "issues.md"
    issue_text = "\n".join(
        [
            "# Issue 7: Prompt split",
            "",
            "- **Acceptance criteria**:",
            "  - [ ] Split prompt",
        ]
    )

    prompt = build_prompt(
        instructions, local_issue_work_context(issue_file), issue_text
    )

    expected_lines = [
        "You are running one iteration of the jeeves task loop.",
        "Handle exactly one issue/task from the issue section below.",
        (
            "Use the provided task-handling instructions as the controlling "
            "instructions."
        ),
        (
            "First check uncommitted changes on current branch; if they match "
            "current issue action plan, continue development from them."
        ),
        (
            "Do not commit. Leave all task-owned code, docs, and issue updates "
            "as uncommitted working tree changes for review."
        ),
        (
            "If the task is completed, update the issue file with Results as "
            "appropriate."
        ),
        f"Issue file path: {issue_file}",
        f"Issue source ref: {issue_file}",
        "Issue provider type: local",
        f"Editable workfile path: {issue_file.resolve()}",
        "",
        "Task-handling instructions:",
        "",
        "Line one",
        "Implemented issue: <selected issue title>",
        "",
        "Issue section to handle:",
        "",
        issue_text,
        "",
    ]

    assert prompt == "\n".join(expected_lines)
    assert "completed acceptance criteria as appropriate" not in prompt
    assert IMPLEMENTATION_REPORT_PREFIXES == ("Implemented issue",)


def test_build_review_prompt_includes_review_scope_format_issue_path_and_contract(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_text = "\n".join(
        [
            "# Issue 7: Prompt split",
            "",
            "- **Acceptance criteria**:",
            "  - [ ] Split prompt",
        ]
    )

    prompt = build_review_prompt(
        local_issue_work_context(issue_file), issue_text, base_commit="abc123"
    )

    expected_lines = [
        "/caveman-review",
        "You are running the review stage of one jeeves task loop iteration.",
        (
            "Review the working tree diff from the recorded task base commit to "
            "the current working tree. Do not review only HEAD."
        ),
        "Recorded task base commit: abc123",
        (
            "This is the newest allowed review base. Review exactly "
            "`git diff abc123 --`."
        ),
        (
            "Do not use HEAD, merge-base, main, parent commits, previous "
            "feature commits, or any inferred commit as the review base."
        ),
        (
            "Do not edit code. Do not commit. Only update the provided issue "
            "section in the issue file when needed."
        ),
        (
            "Use git and repository context to inspect the base-to-working-tree "
            "diff and relevant surrounding code with targeted reads and narrow "
            "searches."
        ),
        (
            "Do not run tests, lint, typecheck, builds, format checks, "
            "formatters, package installation commands, or configured "
            "quality-gate commands during review. Do not rerun full gates in "
            "review."
        ),
        (
            "Trust passed harness quality gates as authoritative. If required "
            "gates are missing or unconfigured, report that process gap "
            "instead of running them yourself."
        ),
        (
            "If you need repository context, use diff and inspection commands "
            "only, such as `git diff`, `git status`, `git log`, the "
            "`ast-grep` skill, and targeted reads."
        ),
        (
            "Read harness-owned acceptance state with `acceptance_list` or "
            "`acceptance_summary` before substantial review work starts."
        ),
        (
            "Use acceptance MCP tools as authoritative checklist: mirror "
            "every still-open criterion into `todowrite` before substantial "
            "review work starts, and mark each todo completed only when that "
            "exact criterion has actually been handled."
        ),
        (
            "Report high and medium priority issues by creating new review "
            "follow-up criteria through `acceptance_add`, not by relying on "
            "markdown-only unchecked bullets."
        ),
        (
            "Each added criterion must be a directly actionable review note; "
            "if local markdown history needs to reflect it, use this format:"
        ),
        "- [ ] [Review note] <fix needed>",
        (
            "Do not add low priority issues, nits, style-only comments, or "
            "praise as acceptance criteria."
        ),
        (
            "Update only human-readable history in markdown, such as short "
            "gist in issue Results field."
        ),
        (
            "If there are no high or medium priority issues, add 'Review notes: "
            "none' to Results and add no acceptance criteria."
        ),
        f"Issue file path: {issue_file}",
        f"Issue source ref: {issue_file}",
        "Issue provider type: local",
        f"Editable workfile path: {issue_file.resolve()}",
        "",
        "Issue section to review:",
        "",
        issue_text,
        "",
        "When finished, report in this format only:",
        "",
        "Reviewed issue: <selected issue title>",
        "Base commit: abc123",
        (
            "Findings: <high/medium findings added as review-note criteria, "
            "or none>"
        ),
        "Review notes: <gist added to issue Results>",
        "",
        (
            "First line must start with `Reviewed issue`. Do not output any "
            "other final-report format."
        ),
        "",
    ]

    assert prompt == "\n".join(expected_lines)
    assert REVIEW_REPORT_PREFIXES == ("Reviewed issue",)


def test_build_review_prompt_includes_recorded_quality_gate_summary_when_available(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"

    prompt = build_review_prompt(
        local_issue_work_context(issue_file),
        "# Issue 7: Prompt split\n",
        base_commit="abc123",
        recorded_quality_gates=(
            "`poetry run pytest` status=completed exit=0 elapsed=12.30s "
            "artifacts=stdout=.jeeves/stdout.log, stderr=.jeeves/stderr.log",
        ),
    )

    assert "Recorded harness quality gates from current cycle:" in prompt
    assert (
        "- `poetry run pytest` status=completed exit=0 elapsed=12.30s "
        "artifacts=stdout=.jeeves/stdout.log, stderr=.jeeves/stderr.log"
        in prompt
    )


def test_default_instructions_require_acceptance_tools_and_todo_alignment() -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    assert (
        "Use `acceptance_list` and `acceptance_summary`\n"
        "as authoritative checklist" in DEFAULT_INSTRUCTIONS
    )
    assert (
        "mirror every still-open criterion into active\n`todowrite` list"
        in DEFAULT_INSTRUCTIONS
    )
    assert (
        "Only mutate acceptance state through acceptance MCP tools"
        in DEFAULT_INSTRUCTIONS
    )
    assert (
        "Do not treat markdown\ncheckboxes in issue/workfile as source of truth."
        in DEFAULT_INSTRUCTIONS
    )
    assert "Token discipline:" in DEFAULT_INSTRUCTIONS
    assert "Batch related tool calls in one turn when possible." in DEFAULT_INSTRUCTIONS
    assert (
        "During implementation, run targeted checks only while diagnosing or\n"
        "  repairing a concrete failure." in DEFAULT_INSTRUCTIONS
    )
    assert (
        "If `runtime.quality_gates` is configured, do not run the full\n"
        "  configured gates yourself; leave them to the procedural\n"
        "  `quality_gates` stage." in DEFAULT_INSTRUCTIONS
    )
    assert (
        "If `runtime.quality_gates` is configured, do not run the full\n"
        "configured gates here; leave them to the procedural `quality_gates`\n"
        "stage." in DEFAULT_INSTRUCTIONS
    )


def test_implementation_prompt_has_quality_gate_targeted_check_wording(
    tmp_path: Path,
) -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    prompt = build_prompt(
        DEFAULT_INSTRUCTIONS,
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Prompt split\n",
    )

    assert "runtime.quality_gates" in prompt
    assert (
        "do not run the full\n  configured gates yourself; leave them to the "
        "procedural\n  `quality_gates` stage." in prompt
    )
    assert (
        "If `runtime.quality_gates` is configured, do not run the full\n"
        "configured gates here; leave them to the procedural `quality_gates`\n"
        "stage." in prompt
    )
    assert "diagnosing or\n  repairing a concrete failure." in prompt


def test_implementation_prompt_reserves_configured_quality_gates(
    tmp_path: Path,
) -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    prompt = build_prompt(
        DEFAULT_INSTRUCTIONS,
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Prompt split\n",
    )

    assert "leave them to the procedural\n  `quality_gates` stage." in prompt
    assert "do not run the full\n  configured gates yourself" in prompt


def test_implementation_prompt_allows_targeted_checks(tmp_path: Path) -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    prompt = build_prompt(
        DEFAULT_INSTRUCTIONS,
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Prompt split\n",
    )

    assert (
        "During implementation, run targeted checks only while diagnosing or\n"
        "  repairing a concrete failure." in prompt
    )


def test_implementation_and_review_prompts_reference_exposed_acceptance_tool_names(
    tmp_path: Path,
) -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    issue_file = tmp_path / "issues.md"
    issue_text = "# Issue 7: Prompt split\n"

    implementation_prompt = build_prompt(
        DEFAULT_INSTRUCTIONS,
        local_issue_work_context(issue_file),
        issue_text,
    )
    review_prompt = build_review_prompt(
        local_issue_work_context(issue_file), issue_text, base_commit="abc123"
    )

    for prompt in (implementation_prompt, review_prompt):
        assert "acceptance_list" in prompt
        assert "acceptance_summary" in prompt
        assert "acceptance_add" in prompt
        assert "jeeves-acceptance-state" not in prompt


def test_build_prompt_keeps_local_issue_file_path_text_when_workfile_resolves_absolute(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "docs" / "issues").mkdir(parents=True)
    monkeypatch.chdir(repo)
    issue_file = Path("docs/issues/087.md")
    issue_text = "# Issue 87: Prompt path\n"

    prompt = build_prompt(
        "Line one\n", local_issue_work_context(issue_file), issue_text
    )

    assert f"Issue file path: {issue_file}" in prompt
    assert f"Issue file path: {(repo / issue_file).resolve()}" not in prompt
    assert f"Editable workfile path: {(repo / issue_file).resolve()}" in prompt


def test_build_prompt_for_remote_provider_targets_local_workfile_only(
    tmp_path: Path,
) -> None:
    workfile = tmp_path / "materialized-issue.md"
    issue_text = "# Issue 87: Provider prompt\n"

    prompt = build_prompt(
        "/caveman\n",
        IssueWorkContext(
            provider_type="github",
            source_display_ref="github:org/repo#87",
            editable_workfile=workfile,
            source_issue_file=None,
        ),
        issue_text,
    )

    assert "update only the local issue workfile" in prompt
    assert "completed acceptance criteria as appropriate" not in prompt
    assert "Issue source ref: github:org/repo#87" in prompt
    assert "Issue provider type: github" in prompt
    assert f"Editable workfile path: {workfile}" in prompt
    assert (
        "Do not update the remote issue body, status, comments, or description."
        in prompt
    )
    assert "Do not add labels to the remote issue; the harness owns labels." in prompt


def test_build_review_prompt_for_remote_provider_prohibits_remote_issue_updates(
    tmp_path: Path,
) -> None:
    workfile = tmp_path / "materialized-issue.md"
    issue_text = "# Issue 87: Provider prompt\n"

    prompt = build_review_prompt(
        IssueWorkContext(
            provider_type="github",
            source_display_ref="github:org/repo#87",
            editable_workfile=workfile,
            source_issue_file=None,
        ),
        issue_text,
        base_commit="abc123",
    )

    assert (
        "Only update the provided issue section in the local workfile when needed."
        in prompt
    )
    assert (
        "Update only the local workfile. Do not update the remote issue body, "
        "status, comments, or description." in prompt
    )
    assert "Do not add labels to the remote issue; the harness owns labels." in prompt


def test_build_prompt_recovery_context_prioritizes_recovery_summary_over_raw_output(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"
    prompt = build_prompt(
        "Line one\nImplemented issue: <selected issue title>\n",
        local_issue_work_context(issue_file),
        "# Issue 7: Prompt split\n",
        recovery_context=StageRecoveryContext(
            stage_name="implementation",
            prior_status="failed",
            prior_attempt_number=2,
            artifact_paths=(
                StageArtifactReference(
                    name="recovery_summary_md", path="iteration-001/recovery-summary.md"
                ),
                StageArtifactReference(
                    name="recovery_summary_json",
                    path="iteration-001/recovery-summary.json",
                ),
                StageArtifactReference(
                    name="output", path="iteration-001/iteration-001-implement.output"
                ),
            ),
            base_git_branch="main",
            base_git_commit="abc123",
            current_git_branch="issue-7",
            current_git_commit="def456",
        ),
    )

    assert "recovery_summary_md: iteration-001/recovery-summary.md" in prompt
    assert "Read compact summaries first" in prompt
    assert "Do not read raw `*.output` or large stdout/stderr wholesale" in prompt
    assert prompt.index("recovery_summary_md") < prompt.index("output: iteration-001/")


def test_build_prompt_includes_token_economy_rules_for_narrow_reads_and_targeted_checks(
    tmp_path: Path,
) -> None:
    from jeeves_core.core.instructions import DEFAULT_INSTRUCTIONS

    prompt = build_prompt(
        DEFAULT_INSTRUCTIONS,
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Prompt split\n",
    )

    assert "Token discipline:" in prompt
    assert (
        "Read narrowly. Prefer the `ast-grep` skill over basic `grep`, small\n"
        "  `read` windows, and exact files over broad exploration or large\n"
        "  transcript reads." in prompt
    )
    assert prompt.count("Token discipline:") == 1
    assert (
        "diagnosing or\n"
        "  repairing a concrete failure." in prompt
    )
    assert (
        "If `runtime.quality_gates` is configured, do not run the full\n"
        "configured gates here; leave them to the procedural `quality_gates`\n"
        "stage." in prompt
    )


def test_build_review_prompt_explicitly_forbids_quality_gate_reruns(
    tmp_path: Path,
) -> None:
    prompt = build_review_prompt(
        local_issue_work_context(tmp_path / "issues.md"),
        "# Issue 7: Prompt split\n",
        base_commit="abc123",
    )

    assert "Review exactly `git diff abc123 --`." in prompt
    assert "Do not rerun full gates in review." in prompt
