from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.prompt_renderer import render_prompt_template

if TYPE_CHECKING:
    from jeeves_core.execution.stages import StageRecoveryContext

IMPLEMENTATION_REPORT_PREFIXES = ("Implemented issue",)
REVIEW_REPORT_PREFIXES = ("Reviewed issue",)
PLANNING_REPORT_PREFIXES = ("Planned issue",)


@dataclass(frozen=True)
class _ImplementationPromptContext:
    instructions_text: str
    update_instruction: str
    issue_work_context_lines: tuple[str, ...]
    remote_provider_rules: tuple[str, ...]
    issue_text: str
    recovery_context: StageRecoveryContext | None


@dataclass(frozen=True)
class _ReviewPromptContext:
    update_instruction: str
    base_commit: str
    recorded_quality_gates: tuple[str, ...]
    issue_work_context_lines: tuple[str, ...]
    remote_provider_rules: tuple[str, ...]
    issue_text: str
    recovery_context: StageRecoveryContext | None


@dataclass(frozen=True)
class _PlanningPromptContext:
    issue_work_context_lines: tuple[str, ...]
    issue_text: str
    existing_tasks: dict[str, object]
    recovery_context: StageRecoveryContext | None


def _issue_work_context_lines(work_context: IssueWorkContext) -> list[str]:
    lines = [
        f"Issue source ref: {work_context.source_display_ref}",
        f"Issue provider type: {work_context.provider_type}",
        f"Editable workfile path: {work_context.editable_workfile}",
    ]
    if work_context.is_local_provider:
        lines.insert(0, f"Issue file path: {work_context.source_display_ref}")
    return lines


def _remote_provider_rules(work_context: IssueWorkContext) -> tuple[str, ...]:
    if work_context.is_local_provider:
        return ()
    return (
        "Do not update the remote issue body, status, comments, or description.",
        "Do not add labels to the remote issue; the harness owns labels.",
    )


def build_prompt(
    instructions: str,
    work_context: IssueWorkContext,
    issue_text: str,
    *,
    recovery_context: StageRecoveryContext | None = None,
) -> str:
    update_instruction = (
        "If the task is completed, update the issue file with Results as "
        "appropriate."
        if work_context.is_local_provider
        else (
            "If the task is completed, update only the local issue workfile "
            "with Results as appropriate."
        )
    )
    return render_prompt_template(
        "implementation.md.j2",
        _ImplementationPromptContext(
            instructions_text=instructions.rstrip("\n"),
            update_instruction=update_instruction,
            issue_work_context_lines=tuple(_issue_work_context_lines(work_context)),
            remote_provider_rules=_remote_provider_rules(work_context),
            issue_text=issue_text.rstrip("\n"),
            recovery_context=recovery_context,
        ),
    )


def build_review_prompt(
    work_context: IssueWorkContext,
    issue_text: str,
    *,
    base_commit: str,
    recorded_quality_gates: tuple[str, ...] = (),
    recovery_context: StageRecoveryContext | None = None,
) -> str:
    update_instruction = (
        "Do not edit code. Do not commit. Only update the provided issue "
        "section in the issue file when needed."
        if work_context.is_local_provider
        else (
            "Do not edit code. Do not commit. Only update the provided issue "
            "section in the local workfile when needed."
        )
    )
    remote_provider_rules = _remote_provider_rules(work_context)
    if remote_provider_rules:
        remote_provider_rules = (
            "Update only the local workfile. Do not update the remote issue body, "
            "status, comments, or description.",
            remote_provider_rules[1],
        )
    return render_prompt_template(
        "review.md.j2",
        _ReviewPromptContext(
            update_instruction=update_instruction,
            base_commit=base_commit,
            recorded_quality_gates=recorded_quality_gates,
            issue_work_context_lines=tuple(_issue_work_context_lines(work_context)),
            remote_provider_rules=remote_provider_rules,
            issue_text=issue_text.rstrip("\n"),
            recovery_context=recovery_context,
        ),
    )


def build_planning_prompt(
    work_context: IssueWorkContext,
    issue_text: str,
    *,
    existing_tasks: dict[str, object],
    recovery_context: StageRecoveryContext | None = None,
) -> str:
    return render_prompt_template(
        "planning.md.j2",
        _PlanningPromptContext(
            issue_work_context_lines=tuple(_issue_work_context_lines(work_context)),
            issue_text=issue_text.rstrip("\n"),
            existing_tasks=existing_tasks,
            recovery_context=recovery_context,
        ),
    )
