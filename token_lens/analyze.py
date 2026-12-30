"""Top-level analyzer: turns a trace into an AnalysisReport."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

from .boilerplate import aggregate_risk, boilerplate_ratio, positional_penalty
from .parse import load_trace, parse_trace
from .pricing import estimate_cost
from .recommend import build_recommendations
from .score import best_score
from .tokenize import resolve_encoder
from .types import (
    AnalysisReport,
    ChunkInfo,
    MessageRecord,
    ZoneBreakdown,
    ZoneKind,
)
from .ablation import score_chunk_usefulness


def _encoder_to_backend(source: str, custom_used: bool):
    """Map a TokenEncoder.source label + custom_used flag to (TokenizerBackend, is_approximate)."""
    from .types import TokenizerBackend
    if custom_used:
        return TokenizerBackend.CUSTOM, False
    if source == "tiktoken":
        return TokenizerBackend.TIKTOKEN, False
    if source in ("transformers", "tokenizers"):
        return TokenizerBackend.HUGGINGFACE, False
    return TokenizerBackend.HEURISTIC, True


_ZONE_ORDER: list[ZoneKind] = [
    ZoneKind.SYSTEM,
    ZoneKind.TOOL_SCHEMA,
    ZoneKind.FEW_SHOT,
    ZoneKind.RAG,
    ZoneKind.HISTORY,
    ZoneKind.USER,
    ZoneKind.ASSISTANT,
    ZoneKind.UNKNOWN,
]


def _zone_breakdown(messages: list[MessageRecord]) -> list[ZoneBreakdown]:
    total = sum(m.token_count for m in messages) or 1
    by_zone: dict[ZoneKind, dict[str, int]] = {}
    for m in messages:
        d = by_zone.setdefault(m.zone, {"tokens": 0, "chars": 0, "msgs": 0})
        d["tokens"] += m.token_count
        d["chars"] += m.char_count
        d["msgs"] += 1
    out: list[ZoneBreakdown] = []
    for z in _ZONE_ORDER:
        if z not in by_zone:
            continue
        d = by_zone[z]
        out.append(
            ZoneBreakdown(
                zone=z,
                message_count=d["msgs"],
                token_count=d["tokens"],
                char_count=d["chars"],
                pct_of_total=d["tokens"] / total,
            )
        )
    return out


def _find_query_text(messages: list[MessageRecord]) -> str:
    # Use the last user message as the canonical query text. If none, use the
    # last non-system message; otherwise empty.
    for m in reversed(messages):
        if m.zone == ZoneKind.USER:
            return m.content
    for m in reversed(messages):
        if m.zone not in (ZoneKind.SYSTEM, ZoneKind.TOOL_SCHEMA):
            return m.content
    return ""


def _is_rag_message(m: MessageRecord) -> bool:
    """True when a parsed message is RAG context.

    The parser classifies RAG two ways and neither implies the other:

    * by key hint (``context_docs``, ``search_results``, ...) — sets ``m.zone``
      to ``ZoneKind.RAG`` and leaves ``metadata`` without a ``zone`` key;
    * by an explicit per-message ``metadata.zone == "rag"`` — leaves ``m.zone``
      at whatever the role implies.

    Scoring chunks with one selector and ablation with the other made the two
    mutually exclusive: the bundled sample trace got 4 chunks and no ablation,
    a trace tagged via metadata got ablation and no chunks.
    """

    if m.zone == ZoneKind.RAG:
        return True
    meta = m.metadata if isinstance(m.metadata, dict) else {}
    return str(meta.get("zone", "")).lower() == ZoneKind.RAG.value


def _build_chunks(
    messages: list[MessageRecord], encoder
) -> tuple[list[ChunkInfo], str]:
    """Score every RAG / chunk-like message against the inferred query."""

    rag = [m for m in messages if _is_rag_message(m)]
    if not rag:
        return [], ""
    query = _find_query_text(messages)
    out: list[ChunkInfo] = []
    for i, m in enumerate(rag):
        score, method = best_score(query, m.content) if query else (0.0, "ngram")
        out.append(
            ChunkInfo(
                index=i,
                text=m.content,
                token_count=m.token_count,
                char_count=m.char_count,
                position=i,
                score=score,
                method=method,
                boilerplate_ratio=boilerplate_ratio(m.content),
                positional_penalty=positional_penalty(i, len(rag)),
            )
        )
    return out, query


def analyze_trace(trace: Any, config: Mapping[str, Any] | None = None) -> AnalysisReport:
    """Analyze an already-parsed trace object."""

    cfg = dict(config or {})
    model = str(cfg.get("model") or (trace.get("model") if isinstance(trace, dict) else "") or "")
    tokenizer_override = cfg.get("tokenizer") or model
    custom_path = cfg.get("custom_tokenizer_path")
    price_override = cfg.get("price_per_1k")

    encoder = resolve_encoder(tokenizer_override, custom_path=custom_path)
    custom_used = bool(custom_path) and encoder.source == "tokenizers" and ("custom" in encoder.name.lower())
    backend, is_approx = _encoder_to_backend(encoder.source, custom_used)
    warnings: list[str] = []
    messages = parse_trace(trace)
    if not messages:
        warnings.append("No messages parsed from trace.")

    # Tokenize each message
    for m in messages:
        m.token_count = encoder.tokens(m.content)

    total_tokens = sum(m.token_count for m in messages)
    total_chars = sum(m.char_count for m in messages)

    zones = _zone_breakdown(messages)
    chunks, _query = _build_chunks(messages, encoder)
    boiler = aggregate_risk(chunks) if chunks else aggregate_risk([])

    # Ablation: score RAG chunks against the inferred query. None when no RAG
    # zone is present. Chunks and ablation now share one selector and one
    # query, so the two features can never disagree about what RAG is.
    ablation = None
    rag_chunks = [m for m in messages if _is_rag_message(m)]
    if rag_chunks:
        query = _find_query_text(messages)
        ablation = score_chunk_usefulness(rag_chunks, query)

    cost, cost_label = estimate_cost(model, total_tokens, price_override)

    base = AnalysisReport(
        model=model,
        encoder_label=encoder.name,
        tokenizer_source=encoder.source,
        total_tokens=total_tokens,
        total_chars=total_chars,
        message_count=len(messages),
        estimated_cost_usd=cost,
        cost_model_label=cost_label,
        zones=zones,
        chunks=chunks,
        messages=messages,
        boilerplate=boiler,
        config=cfg,
        warnings=warnings,
        tokenizer_backend=backend,
        tokenizer_name=encoder.name,
        is_approximate=is_approx,
        ablation=ablation,
    )
    # Recommendations need cost/zone info but live on the report itself.
    base.recommendations = build_recommendations(base)
    return base


def analyze_file(path: str | Path, config: Mapping[str, Any] | None = None) -> AnalysisReport:
    """Load and analyze a JSON trace file."""

    return analyze_trace(load_trace(path), config=config)


__all__ = ["analyze_trace", "analyze_file"]
