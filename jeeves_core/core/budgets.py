from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from jeeves_core.core.config import BudgetConfig
from jeeves_core.core.reports import UsageTotals
from jeeves_core.persistence.run_manifest import RunManifest

BudgetMetric = Literal["tokens", "cost"]
BudgetScope = Literal["stage", "run"]
BudgetTiming = Literal["before_stage", "during_stage", "after_stage"]
BudgetStatus = Literal["allowed", "exceeded"]


@dataclass(frozen=True)
class BudgetDecision:
    timing: BudgetTiming
    stage_name: str
    scope: BudgetScope
    metric: BudgetMetric
    status: BudgetStatus
    observed: int | float
    limit: int | float
    message: str


def calculate_cost(usage: UsageTotals, price_per_million: float | None) -> float | None:
    if price_per_million is None:
        return None
    return usage.total_tokens * price_per_million / 1_000_000


def accumulated_usage(manifest: RunManifest) -> UsageTotals:
    total = UsageTotals()
    for issue_entry in manifest.selected_issues:
        stage_entries: list[object] = []
        group_entry = issue_entry.get("issue_group")
        if isinstance(group_entry, dict):
            parent_stages = group_entry.get("parent_stages")
            if isinstance(parent_stages, list):
                stage_entries.extend(parent_stages)
            atomic_tasks = group_entry.get("atomic_tasks")
            if isinstance(atomic_tasks, list):
                for task_entry in atomic_tasks:
                    if not isinstance(task_entry, dict):
                        continue
                    task_stages = task_entry.get("stages")
                    if isinstance(task_stages, list):
                        stage_entries.extend(task_stages)
        else:
            stages = issue_entry.get("stages")
            if isinstance(stages, list):
                stage_entries.extend(stages)
        for stage_entry in stage_entries:
            if not isinstance(stage_entry, dict):
                continue
            token_usage = stage_entry.get("token_usage")
            if isinstance(token_usage, dict):
                total = total + UsageTotals.from_dict(token_usage)
    return total


def evaluate_budgets(
    budgets: BudgetConfig,
    *,
    timing: BudgetTiming,
    stage_name: str,
    run_usage: UsageTotals,
    stage_usage: UsageTotals | None,
) -> list[BudgetDecision]:
    decisions: list[BudgetDecision] = []
    decisions.extend(
        _token_decisions(
            budgets,
            timing=timing,
            stage_name=stage_name,
            run_usage=run_usage,
            stage_usage=stage_usage,
        )
    )
    decisions.extend(
        _cost_decisions(
            budgets,
            timing=timing,
            stage_name=stage_name,
            run_usage=run_usage,
            stage_usage=stage_usage,
        )
    )
    return decisions


def _token_decisions(
    budgets: BudgetConfig,
    *,
    timing: BudgetTiming,
    stage_name: str,
    run_usage: UsageTotals,
    stage_usage: UsageTotals | None,
) -> list[BudgetDecision]:
    decisions: list[BudgetDecision] = []
    if budgets.max_run_tokens is not None:
        decisions.append(
            _decision(
                timing=timing,
                stage_name=stage_name,
                scope="run",
                metric="tokens",
                observed=run_usage.total_tokens,
                limit=budgets.max_run_tokens,
            )
        )
    if budgets.max_stage_tokens is not None and stage_usage is not None:
        decisions.append(
            _decision(
                timing=timing,
                stage_name=stage_name,
                scope="stage",
                metric="tokens",
                observed=stage_usage.total_tokens,
                limit=budgets.max_stage_tokens,
            )
        )
    return decisions


def _cost_decisions(
    budgets: BudgetConfig,
    *,
    timing: BudgetTiming,
    stage_name: str,
    run_usage: UsageTotals,
    stage_usage: UsageTotals | None,
) -> list[BudgetDecision]:
    decisions: list[BudgetDecision] = []
    if budgets.token_price_per_million is None:
        return decisions
    if budgets.max_run_cost is not None:
        observed = calculate_cost(run_usage, budgets.token_price_per_million)
        assert observed is not None
        decisions.append(
            _decision(
                timing=timing,
                stage_name=stage_name,
                scope="run",
                metric="cost",
                observed=observed,
                limit=budgets.max_run_cost,
            )
        )
    if budgets.max_stage_cost is not None and stage_usage is not None:
        observed = calculate_cost(stage_usage, budgets.token_price_per_million)
        assert observed is not None
        decisions.append(
            _decision(
                timing=timing,
                stage_name=stage_name,
                scope="stage",
                metric="cost",
                observed=observed,
                limit=budgets.max_stage_cost,
            )
        )
    return decisions


def _decision(
    *,
    timing: BudgetTiming,
    stage_name: str,
    scope: BudgetScope,
    metric: BudgetMetric,
    observed: int | float,
    limit: int | float,
) -> BudgetDecision:
    exceeded = observed > limit
    status: BudgetStatus = "exceeded" if exceeded else "allowed"
    if metric == "cost":
        observed_text = f"{float(observed):.6f}"
        limit_text = f"{float(limit):.6f}"
    else:
        observed_text = str(int(observed))
        limit_text = str(int(limit))
    return BudgetDecision(
        timing=timing,
        stage_name=stage_name,
        scope=scope,
        metric=metric,
        status=status,
        observed=observed,
        limit=limit,
        message=(
            f"{scope} {metric} budget {status} for {stage_name}: "
            f"observed={observed_text} limit={limit_text}"
        ),
    )
