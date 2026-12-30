"""Cross-trace recommendation engine."""
from __future__ import annotations

from .store import TraceStore
from .types import CrossTraceRecommendation, ParetoCurve, ParetoPoint


_DEFAULT_COST_PER_1K = 0.005

#: Upper bound on the ablation-row scan used to count distinct traces. A store
#: larger than this would under-count the coverage denominator, so the value is
#: deliberately far above any realistic local store.
_ABLATION_SCAN_LIMIT = 1_000_000


def _confidence(coverage, mean_usefulness):
    if coverage >= 0.95 and mean_usefulness < 0.1:
        return "high"
    if coverage >= 0.9:
        return "medium"
    return "low"


def _distinct_trace_count(store, aggregates):
    """Distinct traces that contributed ablation rows — the coverage denominator.

    ``aggregate_ablations`` reports ``COUNT(DISTINCT trace_id)`` *per chunk*, so
    the largest per-chunk count equals the trace count only when some chunk
    appears in every trace that carries chunk data. Using it as the denominator
    inflates coverage for every other chunk: with 100 traces split across two
    chunks, both reported 50/50 = 1.0 instead of 0.50, and a
    ``min_coverage=0.9`` gate passed them.

    Traces with no RAG chunks contribute no rows and so fall outside the
    population — a chunk cannot appear in a trace that carries no chunk data.
    Counting them would deflate every coverage value by the fraction of traces
    that were never eligible.

    Costs one scan of the ablations table. ``recent_ablations`` is used rather
    than a new ``COUNT(DISTINCT)`` query to keep this change off the store.
    """
    scan = getattr(store, "recent_ablations", None)
    if scan is not None:
        rows = scan(limit=_ABLATION_SCAN_LIMIT)
        if rows:
            return len({r["trace_id"] for r in rows})
    # Duck-typed store without the scan accessor: fall back to the largest
    # per-chunk count, which is a lower bound on the true denominator.
    return max((int(a.get("trace_count") or 0) for a in aggregates), default=0)


def recommend_across_traces(store, min_coverage=0.9, min_usefulness=0.2, cost_per_1k=_DEFAULT_COST_PER_1K):
    aggregates = store.aggregate_ablations()
    if not aggregates:
        return []
    total_traces = _distinct_trace_count(store, aggregates) or 1
    recs = []
    for agg in aggregates:
        chunk_id = str(agg.get("chunk_id", ""))
        if not chunk_id:
            continue
        trace_count = int(agg.get("trace_count") or 0)
        mean_use = float(agg.get("mean_usefulness") or 0.0)
        total_tokens = int(agg.get("total_tokens") or 0)
        coverage = trace_count / total_traces if total_traces else 0.0
        if coverage < min_coverage:
            continue
        if mean_use >= min_usefulness:
            continue
        # total_tokens is SUM(tokens) over the traces the chunk actually
        # appeared in, so it already reflects presence. Discounting it again by
        # coverage under-reports savings for any chunk below full coverage.
        token_reduction = int(total_tokens)
        cost_reduction = round((token_reduction / 1000.0) * cost_per_1k, 6)
        quality_delta = round(mean_use - 1.0, 4)
        recs.append(CrossTraceRecommendation(
            action="remove_chunks",
            targets=[chunk_id],
            token_reduction=token_reduction,
            cost_reduction_usd=cost_reduction,
            trace_coverage=round(coverage, 4),
            quality_delta=quality_delta,
            confidence=_confidence(coverage, mean_use),
        ))
    recs.sort(key=lambda r: r.token_reduction, reverse=True)
    return recs


def compute_pareto(store, max_points=10):
    aggregates = store.aggregate_ablations()
    if not aggregates:
        return ParetoCurve(points=[ParetoPoint(tokens=0, quality=1.0, label="baseline")])
    candidates = sorted(aggregates, key=lambda a: float(a.get("mean_usefulness", 1.0)))
    total_tokens = sum(int(a.get("total_tokens", 0)) for a in candidates) or 1
    weighted_sum = sum(float(a.get("mean_usefulness", 0.0)) * int(a.get("total_tokens", 0)) for a in candidates)
    # Quality is the fraction of the baseline usefulness mass still present, so
    # the baseline point is 1.0 and every removal strictly lowers it. Dividing by
    # the *remaining* token count instead would report the mean usefulness of
    # what's left — which rises when junk is removed, so the frontier filter
    # below discards exactly the points where removing chunks pays off.
    base_quality = 1.0
    points = [ParetoPoint(tokens=int(total_tokens), quality=base_quality, label="baseline")]
    cumulative_removed_tokens = 0
    cumulative_removed_weight = 0.0
    n = len(candidates)
    sample_at = sorted(set([0, n - 1] + [int(n * (i + 1) / max_points) for i in range(max_points - 1)]))
    cum_removed_count = 0
    for idx, agg in enumerate(candidates):
        tokens = int(agg.get("total_tokens", 0))
        use = float(agg.get("mean_usefulness", 0.0))
        cumulative_removed_tokens += tokens
        cumulative_removed_weight += use * tokens
        cum_removed_count += 1
        if idx in sample_at:
            new_tokens = total_tokens - cumulative_removed_tokens
            if weighted_sum > 0:
                new_quality = (weighted_sum - cumulative_removed_weight) / weighted_sum
            else:
                # Every chunk scores 0.0: nothing is retained by any removal.
                new_quality = 0.0 if cumulative_removed_tokens > 0 else base_quality
            points.append(ParetoPoint(tokens=int(new_tokens), quality=round(max(0.0, min(1.0, new_quality)), 4), label="remove " + str(cum_removed_count)))
    filtered = [points[0]]
    for p in points[1:]:
        if p.quality < filtered[-1].quality - 0.001:
            filtered.append(p)
    return ParetoCurve(points=filtered)


__all__ = ["recommend_across_traces", "compute_pareto"]
