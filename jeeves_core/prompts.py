from __future__ import annotations

from jeeves_core.issue_work import IssueWorkContext

IMPLEMENTATION_REPORT_PREFIXES = ("Implemented issue",)
REVIEW_REPORT_PREFIXES = ("Reviewed issue",)


def _issue_work_context_lines(work_context: IssueWorkContext) -> list[str]:
    lines = [
        f"Issue source ref: {work_context.source_display_ref}",
        f"Issue provider type: {work_context.provider_type}",
        f"Editable workfile path: {work_context.editable_workfile}",
    ]
    if work_context.is_local_provider:
        lines.insert(0, f"Issue file path: {work_context.source_display_ref}")
    return lines


def build_prompt(
    instructions: str, work_context: IssueWorkContext, issue_text: str
) -> str:
    instructions_text = instructions
    update_instruction = (
        "If the task is completed, update the issue file with Results and "
        "completed acceptance criteria as appropriate."
        if work_context.is_local_provider
        else (
            "If the task is completed, update only the local issue workfile "
            "with Results and completed acceptance criteria as appropriate."
        )
    )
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
            update_instruction,
            *_issue_work_context_lines(work_context),
            *(
                [
                    (
                        "Do not update the remote issue body, status, comments, "
                        "or description."
                    ),
                    "Do not add labels to the remote issue; the harness owns labels.",
                ]
                if not work_context.is_local_provider
                else []
            ),
            "",
            "Task-handling instructions:",
            "",
            instructions_text.rstrip("\n"),
            "",
            "Issue section to handle:",
            "",
            issue_text.rstrip("\n"),
            "",
        ]
    )


def build_review_prompt(work_context: IssueWorkContext, issue_text: str) -> str:
    update_instruction = (
        "Do not edit code. Do not commit. Only update the provided issue "
        "section in the issue file when needed."
        if work_context.is_local_provider
        else (
            "Do not edit code. Do not commit. Only update the provided issue "
            "section in the local workfile when needed."
        )
    )
    return "\n".join(
        [
            "/caveman-review",
            "You are running the review stage of one jeeves task loop iteration.",
            "Review only the latest commit on the current branch (HEAD).",
            update_instruction,
            (
                "Use git and repository context to inspect the latest commit diff "
                "and relevant surrounding code."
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
            *_issue_work_context_lines(work_context),
            *(
                [
                    (
                        "Update only the local workfile. Do not update the remote "
                        "issue body, status, comments, or description."
                    ),
                    "Do not add labels to the remote issue; the harness owns labels.",
                ]
                if not work_context.is_local_provider
                else []
            ),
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
