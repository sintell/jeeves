from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jeeves_core.execution.issue_work import IssueWorkContext
from jeeves_core.execution.prompt_renderer import render_prompt_template
from jeeves_core.issues.parsing import parse_issue_text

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
    planning_risk: "_PlanningRiskContext"
    recovery_context: StageRecoveryContext | None


@dataclass(frozen=True)
class _PlanningRiskContext:
    level: str
    score: int
    acceptance_count: int
    issue_text_chars: int
    matched_signals: tuple[str, ...]
    prior_token_diagnostics: tuple[str, ...]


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


_PLANNING_SIGNAL_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "provider",
        (
            r"\bprovider\b",
            r"\bgithub\b",
            r"\bforgejo\b",
            r"\bjira\b",
            r"\bapi\b",
            r"\bwebhook\b",
            r"\bprotocol\b",
        ),
    ),
    (
        "config",
        (
            r"\bconfig(?:uration)?\b",
            r"\bcli\b",
            r"\benv\b",
            r"\bmanifest\b",
            r"\bvalues\b",
            r"\bdocker\b",
            r"\bkubernetes\b",
        ),
    ),
    (
        "test",
        (
            r"\btests?\b",
            r"\bpytest\b",
            r"\bregression\b",
            r"\bcoverage\b",
        ),
    ),
    (
        "doc",
        (
            r"\bdocs?\b",
            r"\breadme\b",
            r"\bdocumentation\b",
            r"\bguide\b",
            r"\bchangelog\b",
        ),
    ),
)


def _planning_signal_matches(issue_text: str) -> tuple[str, ...]:
    lowered = issue_text.lower()
    matches: list[str] = []
    for signal_name, patterns in _PLANNING_SIGNAL_PATTERNS:
        if any(re.search(pattern, lowered) for pattern in patterns):
            matches.append(signal_name)
    return tuple(matches)


def _planning_prior_token_diagnostics(
    recovery_context: StageRecoveryContext | None,
) -> tuple[str, ...]:
    if recovery_context is None:
        return ()
    diagnostics: list[str] = []
    token_usage = getattr(recovery_context, "token_usage", None)
    if isinstance(token_usage, dict):
        diagnostics.append(
            (
                "tokens total={total} input={input} output={output} "
                "reasoning={reasoning}"
            ).format(
                total=token_usage.get("total_tokens", 0),
                input=token_usage.get("input_tokens", 0),
                output=token_usage.get("output_tokens", 0),
                reasoning=token_usage.get("reasoning_tokens", 0),
            )
        )
    largest_tool = getattr(recovery_context, "largest_tool_output_source", None)
    if isinstance(largest_tool, str) and largest_tool:
        diagnostics.append(f"largest_tool_output={largest_tool}")
    return tuple(diagnostics)


def _planning_risk_score(
    *,
    acceptance_count: int,
    issue_text_chars: int,
    matched_signal_count: int,
    prior_token_diagnostics: tuple[str, ...],
) -> int:
    score = 0
    if acceptance_count >= 8:
        score += 3
    elif acceptance_count >= 5:
        score += 2
    elif acceptance_count >= 3:
        score += 1

    if issue_text_chars >= 4000:
        score += 3
    elif issue_text_chars >= 2000:
        score += 2
    elif issue_text_chars >= 1000:
        score += 1

    if matched_signal_count >= 3:
        score += 3
    elif matched_signal_count == 2:
        score += 2
    elif matched_signal_count == 1 and acceptance_count >= 5:
        score += 1

    if prior_token_diagnostics:
        score += 1
    return score


def _planning_risk_level(score: int) -> str:
    if score >= 5:
        return "high"
    if score >= 2:
        return "elevated"
    return "low"


def _planning_risk_context(
    issue_text: str,
    *,
    recovery_context: StageRecoveryContext | None,
) -> _PlanningRiskContext:
    parsed_issue = parse_issue_text(issue_text)
    acceptance_count = parsed_issue.acceptance_total_count
    issue_text_chars = len(issue_text)
    matched_signals = _planning_signal_matches(issue_text)
    prior_token_diagnostics = _planning_prior_token_diagnostics(recovery_context)
    score = _planning_risk_score(
        acceptance_count=acceptance_count,
        issue_text_chars=issue_text_chars,
        matched_signal_count=len(matched_signals),
        prior_token_diagnostics=prior_token_diagnostics,
    )
    return _PlanningRiskContext(
        level=_planning_risk_level(score),
        score=score,
        acceptance_count=acceptance_count,
        issue_text_chars=issue_text_chars,
        matched_signals=matched_signals,
        prior_token_diagnostics=prior_token_diagnostics,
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
            planning_risk=_planning_risk_context(
                issue_text,
                recovery_context=recovery_context,
            ),
            recovery_context=recovery_context,
        ),
    )
