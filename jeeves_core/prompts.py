from __future__ import annotations

from pathlib import Path

IMPLEMENTATION_REPORT_PREFIXES = ("Implemented issue",)
REVIEW_REPORT_PREFIXES = ("Reviewed issue",)


def build_prompt(instruction_file: Path, issues_file: Path, issue_text: str) -> str:
    instructions = instruction_file.read_text(encoding="utf-8")
    return "\n".join(
        [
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
                "If the task is completed, update the issue file with Results and "
                "completed acceptance criteria as appropriate."
            ),
            f"Issue file path: {issues_file}",
            "",
            "Task-handling instructions:",
            "",
            instructions.rstrip("\n"),
            "",
            "Issue section to handle:",
            "",
            issue_text.rstrip("\n"),
            "",
        ]
    )


def build_review_prompt(issues_file: Path, issue_text: str) -> str:
    return "\n".join(
        [
            "/caveman-review",
            "You are running the review stage of one jeeves task loop iteration.",
            "Review only the latest commit on the current branch (HEAD).",
            (
                "Do not edit code. Do not commit. Only update the provided issue "
                "section in the issue file when needed."
            ),
            (
                "Use git and repository context to inspect the latest commit diff "
                "and relevant surrounding code."
            ),
            (
                "Report high and medium priority issues as unchecked acceptance "
                "criteria in the same issue section."
            ),
            (
                "Each added acceptance criterion must be marked as a review note "
                "and be directly actionable, using this format:"
            ),
            "- [ ] [Review note] <fix needed>",
            (
                "Do not add low priority issues, nits, style-only comments, or "
                "praise as acceptance criteria."
            ),
            "Add a short gist from review comments to the issue Results field.",
            (
                "If there are no high or medium priority issues, add 'Review notes: "
                "none' to Results and add no acceptance criteria."
            ),
            f"Issue file path: {issues_file}",
            "",
            "Issue section to review:",
            "",
            issue_text.rstrip("\n"),
            "",
            "When finished, report in this format only:",
            "",
            "Reviewed issue: <selected issue title>",
            "Commit: <reviewed commit hash>",
            "Findings: <high/medium findings added as review-note criteria, or none>",
            "Review notes: <gist added to issue Results>",
            "",
            (
                "First line must start with `Reviewed issue`. Do not output any "
                "other final-report format."
            ),
            "",
        ]
    )
