"""Contract tests for the cross-trace recommendation engine and Pareto frontier.

Each test pins a number the CLI and the web UI report to a user. They are
written against the pre-fix behaviour first: the coverage denominator, the
savings double-discount and the frontier quality metric were all wrong, and
every one of them passed a "looks plausible" check.
"""

import pytest

from token_lens.optimize import compute_pareto, recommend_across_traces
from token_lens.store import TraceStore
from token_lens.types import ParetoCurve


# ---------------------------------------------------------------------------
# Coverage denominator
# ---------------------------------------------------------------------------


def test_coverage_denominator_is_distinct_traces_not_max_chunk_count(tmp_path):
    """No chunk appears in every trace, so max(trace_count) under-counts.

    100 traces; A in 50, B in 40, C in the other 50. max(trace_count) is 50,
    which made A report 50/50 = 1.0 instead of 50/100 = 0.50.
    """
    s = TraceStore(str(tmp_path / "cov.db"))
    for i in range(100):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        if i < 50:
            s.insert_ablation(trace_id=tid, chunk_id="A", usefulness=0.05,
                              verdict="irrelevant", tokens=100)
        if i < 40:
            s.insert_ablation(trace_id=tid, chunk_id="B", usefulness=0.05,
                              verdict="irrelevant", tokens=100)
        if i >= 50:
            s.insert_ablation(trace_id=tid, chunk_id="C", usefulness=0.05,
                              verdict="irrelevant", tokens=100)

    recs = recommend_across_traces(s, min_coverage=0.9, min_usefulness=0.2)
    assert recs == [], "no chunk is in 90% of 100 traces; none may be recommended"
    s.close()


def test_half_coverage_chunk_is_rejected_by_a_090_gate(tmp_path):
    """A chunk in 50 of 100 traces must not survive min_coverage=0.9."""
    s = TraceStore(str(tmp_path / "half.db"))
    for i in range(100):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        if i < 50:
            s.insert_ablation(trace_id=tid, chunk_id="half", usefulness=0.05,
                              verdict="irrelevant", tokens=100)
        else:
            # A filler chunk so max(trace_count) stays at 50 while the store
            # still holds 100 distinct traces with ablation rows.
            s.insert_ablation(trace_id=tid, chunk_id="other", usefulness=0.95,
                              verdict="useful", tokens=100)
    recs = recommend_across_traces(s, min_coverage=0.9, min_usefulness=0.2)
    assert [r.targets for r in recs] == [], "50% coverage must not pass a 90% gate"
    s.close()


def test_coverage_denominator_counts_traces_that_carry_chunk_data(tmp_path):
    """Denominator is the population of traces with ablation rows.

    Traces with no RAG chunks contribute no rows, so they are outside the
    population a chunk could appear in. Here 80 of 100 traces carry chunk data:
    "most" is in all 80 (coverage 1.0), "few" in 20 of them (0.25).
    """
    s = TraceStore(str(tmp_path / "frac.db"))
    for i in range(100):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        if i < 80:
            s.insert_ablation(trace_id=tid, chunk_id="most", usefulness=0.05,
                              verdict="irrelevant", tokens=100)
        if i < 20:
            s.insert_ablation(trace_id=tid, chunk_id="few", usefulness=0.05,
                              verdict="irrelevant", tokens=100)
    recs = recommend_across_traces(s, min_coverage=0.1, min_usefulness=0.2)
    by_target = {r.targets[0]: r for r in recs}
    assert by_target["most"].trace_coverage == pytest.approx(1.0)
    assert by_target["few"].trace_coverage == pytest.approx(0.25)
    s.close()


def test_coverage_is_a_true_fraction_when_chunks_partition_the_traces(tmp_path):
    """Every trace carries a chunk, and no chunk is in all of them.

    100 traces, each with exactly one of two chunks -> denominator 100,
    max(trace_count) 50. The old denominator reported 1.0 for both.
    """
    s = TraceStore(str(tmp_path / "part.db"))
    for i in range(100):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        cid = "left" if i < 50 else "right"
        s.insert_ablation(trace_id=tid, chunk_id=cid, usefulness=0.05,
                          verdict="irrelevant", tokens=100)
    recs = recommend_across_traces(s, min_coverage=0.1, min_usefulness=0.2)
    assert {r.targets[0]: r.trace_coverage for r in recs} == {
        "left": pytest.approx(0.50),
        "right": pytest.approx(0.50),
    }
    s.close()


# ---------------------------------------------------------------------------
# token_reduction
# ---------------------------------------------------------------------------


def test_token_reduction_is_not_discounted_twice_by_coverage(tmp_path):
    """SUM(tokens) already counts only the traces the chunk appeared in.

    Multiplying it by coverage again under-reported savings for every chunk
    below full coverage: 4000 tokens at 0.80 coverage reported 3200.
    """
    s = TraceStore(str(tmp_path / "tok.db"))
    for i in range(100):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        if i < 80:
            s.insert_ablation(trace_id=tid, chunk_id="junk", usefulness=0.05,
                              verdict="irrelevant", tokens=50)
        if i < 100:
            s.insert_ablation(trace_id=tid, chunk_id="anchor", usefulness=0.95,
                              verdict="useful", tokens=10)
    recs = recommend_across_traces(s, min_coverage=0.5, min_usefulness=0.2)
    junk = next(r for r in recs if r.targets == ["junk"])
    # 80 traces x 50 tokens = 4000 real tokens spent on this chunk.
    assert junk.token_reduction == 4000, (
        "savings must equal the tokens actually spent, not tokens * coverage"
    )
    s.close()


def test_token_reduction_matches_store_sum(tmp_path):
    s = TraceStore(str(tmp_path / "sum.db"))
    for i in range(10):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        s.insert_ablation(trace_id=tid, chunk_id="c", usefulness=0.05,
                          verdict="irrelevant", tokens=123)
    recs = recommend_across_traces(s, min_coverage=0.5, min_usefulness=0.2)
    assert recs[0].token_reduction == 1230  # 10 x 123, not 1230 * coverage
    s.close()


# ---------------------------------------------------------------------------
# Pareto quality metric
# ---------------------------------------------------------------------------


def _pareto_store(tmp_path, name="p.db"):
    """bad1 (0.05, 300 tok), bad2 (0.10, 200 tok), good (0.90, 100 tok) x 10."""
    s = TraceStore(str(tmp_path / name))
    for i in range(10):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 600,
                              "cost_usd": 0.001, "messages": [], "zones": []})
        for cid, use, tok in (("bad1", 0.05, 300), ("bad2", 0.10, 200), ("good", 0.90, 100)):
            v = "irrelevant" if use < 0.2 else "useful"
            s.insert_ablation(trace_id=tid, chunk_id=cid, usefulness=use,
                              verdict=v, tokens=tok)
    return s


def test_baseline_quality_is_one(tmp_path):
    s = _pareto_store(tmp_path)
    curve = compute_pareto(s, max_points=5)
    assert curve.points[0].label == "baseline"
    assert curve.points[0].quality == 1.0
    s.close()


def test_removing_junk_keeps_the_frontier_point(tmp_path):
    """The headline case: dropping junk chunks saves tokens at low quality cost.

    The old metric divided by remaining tokens, so removing junk *raised* the
    reported quality and the monotone-decreasing filter then discarded exactly
    the points that make the frontier worth looking at.
    """
    s = _pareto_store(tmp_path)
    curve = compute_pareto(s, max_points=5)
    labels = [p.label for p in curve.points]
    assert len(curve.points) > 2, (
        "frontier collapsed to baseline + terminal; the improving points were "
        "filtered out because quality rose when junk was removed"
    )
    assert any(lbl == "remove 2" for lbl in labels), labels
    s.close()


def test_frontier_quality_is_monotone_decreasing(tmp_path):
    s = _pareto_store(tmp_path)
    curve = compute_pareto(s, max_points=5)
    for a, b in zip(curve.points, curve.points[1:]):
        assert b.quality < a.quality, (a, b)
    s.close()


def test_frontier_tokens_are_monotone_decreasing(tmp_path):
    s = _pareto_store(tmp_path)
    curve = compute_pareto(s, max_points=5)
    for a, b in zip(curve.points, curve.points[1:]):
        assert b.tokens <= a.tokens, (a, b)
    s.close()


def test_quality_stays_within_unit_interval(tmp_path):
    s = _pareto_store(tmp_path)
    curve = compute_pareto(s, max_points=10)
    for p in curve.points:
        assert 0.0 <= p.quality <= 1.0, p
    s.close()


def test_all_zero_usefulness_does_not_divide_by_zero(tmp_path):
    s = TraceStore(str(tmp_path / "zero.db"))
    for i in range(5):
        tid = s.insert_trace({"timestamp": "x", "model": "gpt-4o", "total_tokens": 1,
                              "cost_usd": 0.0, "messages": [], "zones": []})
        s.insert_ablation(trace_id=tid, chunk_id="z", usefulness=0.0,
                          verdict="irrelevant", tokens=100)
    curve = compute_pareto(s, max_points=5)
    assert isinstance(curve, ParetoCurve)
    assert curve.points[0].quality == 1.0
    for p in curve.points:
        assert 0.0 <= p.quality <= 1.0
    s.close()


def test_empty_store_returns_a_baseline_point(tmp_path):
    s = TraceStore(str(tmp_path / "empty.db"))
    curve = compute_pareto(s)
    assert len(curve.points) == 1
    assert curve.points[0].quality == 1.0
    s.close()


def test_duck_typed_store_without_scan_accessor_still_works():
    """A store exposing only aggregate_ablations must not crash the engine."""
    class _Minimal:
        def aggregate_ablations(self):
            return [{"chunk_id": "a", "trace_count": 10, "mean_usefulness": 0.05,
                     "total_tokens": 1000}]

    recs = recommend_across_traces(_Minimal(), min_coverage=0.5, min_usefulness=0.2)
    assert len(recs) == 1
    assert recs[0].targets == ["a"]
