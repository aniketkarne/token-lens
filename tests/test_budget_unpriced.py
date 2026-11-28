"""A cost budget must never pass silently when the cost could not be computed."""
from __future__ import annotations

from token_lens.budget import BudgetConfig, check_budget
from token_lens.types import (
    AnalysisReport,
    BoilerplateStats,
    ZoneBreakdown,
    ZoneKind,
)


def _report(total_tokens=1500, cost_usd=None):
    return AnalysisReport(
        model="unpriced-custom-model",
        encoder_label="heuristic-bpe-lite",
        tokenizer_source="fallback",
        total_tokens=total_tokens,
        total_chars=total_tokens * 4,
        message_count=2,
        estimated_cost_usd=cost_usd,
        cost_model_label=None if cost_usd is None else "override",
        zones=[
            ZoneBreakdown(zone=ZoneKind.RAG, message_count=3, token_count=total_tokens, char_count=total_tokens * 4, pct_of_total=1.0),
        ],
        chunks=[],
        messages=[],
        boilerplate=BoilerplateStats(
            flagged_chunk_count=0,
            flagged_token_total=0,
            avg_boilerplate_ratio=0.0,
            avg_positional_penalty=0.0,
            high_risk=False,
        ),
        config={},
    )


def test_cost_budget_fails_closed_when_cost_unknown():
    cfg = BudgetConfig(cost_usd=0.10)
    breaches = check_budget(cfg, _report(cost_usd=None))
    codes = {b.code for b in breaches}
    assert "cost_unverified" in codes
    (b,) = [b for b in breaches if b.code == "cost_unverified"]
    assert b.severity == "warning"
    assert b.limit == 0.10


def test_no_cost_budget_means_no_cost_unverified():
    cfg = BudgetConfig(total_tokens=10000)
    assert check_budget(cfg, _report(total_tokens=1500, cost_usd=None)) == []


def test_priced_cost_under_limit_stays_clean():
    cfg = BudgetConfig(cost_usd=0.10)
    assert check_budget(cfg, _report(total_tokens=1500, cost_usd=0.05)) == []


def test_unknown_cost_does_not_mask_other_breaches():
    cfg = BudgetConfig(total_tokens=1000, cost_usd=0.10)
    codes = {b.code for b in check_budget(cfg, _report(total_tokens=1500, cost_usd=None))}
    assert "total_tokens" in codes and "cost_unverified" in codes
