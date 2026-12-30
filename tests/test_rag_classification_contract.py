"""Contract tests for RAG classification, boilerplate aggregation and the
/optimize page's HTML escaping.

The RAG selectors for chunk scoring and for ablation were mutually exclusive:
a trace classified by key hint got chunks and no ablation, a trace tagged via
``metadata.zone`` got ablation and no chunks. The bundled sample trace hit the
first case, so the README's headline ablation feature returned ``None`` on the
repo's own example.
"""

import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from token_lens.analyze import analyze_trace
from token_lens.boilerplate import aggregate_risk
from token_lens.parse import parse_trace
from token_lens.server import _ReportStore, build_server
from token_lens.types import ChunkInfo, ZoneKind


def _key_hint_trace():
    """RAG classified by key hint — the shape the bundled sample uses."""
    return {
        "model": "gpt-4o",
        "context_docs": [
            {"text": "Apples are red fruits high in fiber."},
            {"text": "Bananas are yellow tropical fruits."},
        ],
        "messages": [{"role": "user", "content": "Tell me about apples and bananas."}],
    }


def _metadata_tagged_trace():
    """RAG tagged per message via metadata.zone."""
    return {
        "model": "gpt-4o",
        "messages": [
            {"role": "user", "content": "Where is the Eiffel Tower?"},
            {"role": "system", "content": "The Eiffel Tower is in Paris.",
             "metadata": {"zone": "rag", "chunk_id": "c1"}},
            {"role": "system", "content": "Pizza toppings are controversial.",
             "metadata": {"zone": "rag", "chunk_id": "c2"}},
        ],
    }


# ---------------------------------------------------------------------------
# RAG classification: chunks and ablation must agree
# ---------------------------------------------------------------------------


def test_key_hint_trace_gets_both_chunks_and_ablation():
    rep = analyze_trace(_key_hint_trace())
    assert len(rep.chunks) == 2
    assert rep.ablation is not None, (
        "README's headline per-chunk ablation returned None on a key-hint trace"
    )
    assert len(rep.ablation.chunks) == 2


def test_metadata_tagged_trace_gets_both_chunks_and_ablation():
    rep = analyze_trace(_metadata_tagged_trace())
    assert len(rep.chunks) == 2, "chunks missed a metadata-tagged RAG message"
    assert rep.ablation is not None
    assert len(rep.ablation.chunks) == 2


def test_chunk_and_ablation_counts_always_agree():
    for trace in (_key_hint_trace(), _metadata_tagged_trace()):
        rep = analyze_trace(trace)
        assert len(rep.chunks) == len(rep.ablation.chunks)


def test_bundled_sample_trace_produces_ablation():
    """The repo's own example must exercise the feature the README advertises."""
    sample = Path(__file__).resolve().parent.parent / "examples" / "sample_trace.json"
    trace = json.loads(sample.read_text(encoding="utf-8"))
    rep = analyze_trace(trace)
    assert rep.ablation is not None
    assert len(rep.ablation.chunks) == len(rep.chunks) > 0


def test_trace_without_rag_has_no_ablation():
    rep = analyze_trace({
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": "hi"},
        ],
    })
    assert rep.ablation is None
    assert rep.chunks == []


def test_metadata_zone_matching_is_case_insensitive():
    trace = _metadata_tagged_trace()
    for m in trace["messages"]:
        if "metadata" in m:
            m["metadata"]["zone"] = "RAG"
    rep = analyze_trace(trace)
    assert rep.ablation is not None
    assert len(rep.ablation.chunks) == 2


def test_non_dict_metadata_does_not_crash():
    trace = {
        "model": "gpt-4o",
        "messages": [
            {"role": "user", "content": "q"},
            {"role": "system", "content": "doc", "metadata": "not-a-dict"},
        ],
    }
    rep = analyze_trace(trace)
    assert rep.ablation is None


# ---------------------------------------------------------------------------
# aggregate_risk: the signature says Iterable
# ---------------------------------------------------------------------------


def _risky_chunks():
    return [
        ChunkInfo(index=i, text="x", token_count=100, char_count=1, position=i,
                  score=0.1, method="ngram", boilerplate_ratio=0.9,
                  positional_penalty=0.9)
        for i in range(4)
    ]


def test_aggregate_risk_accepts_a_generator():
    """A generator must give the same answer as a list, not a zeroed one."""
    from_list = aggregate_risk(_risky_chunks())
    from_gen = aggregate_risk(c for c in _risky_chunks())
    assert from_gen.avg_boilerplate_ratio == pytest.approx(from_list.avg_boilerplate_ratio)
    assert from_gen.avg_positional_penalty == pytest.approx(from_list.avg_positional_penalty)
    assert from_gen.high_risk == from_list.high_risk
    assert from_gen.flagged_chunk_count == from_list.flagged_chunk_count
    assert from_gen.flagged_token_total == from_list.flagged_token_total


def test_aggregate_risk_generator_does_not_silently_zero_the_averages():
    stats = aggregate_risk(c for c in _risky_chunks())
    assert stats.avg_boilerplate_ratio > 0.0
    assert stats.avg_positional_penalty > 0.0
    assert stats.high_risk is True


def test_aggregate_risk_accepts_an_iterator():
    stats = aggregate_risk(iter(_risky_chunks()))
    assert stats.flagged_chunk_count == 4
    assert stats.high_risk is True


def test_aggregate_risk_on_empty_input():
    stats = aggregate_risk([])
    assert stats.flagged_chunk_count == 0
    assert stats.flagged_token_total == 0
    assert stats.high_risk is False


# ---------------------------------------------------------------------------
# /optimize escaping
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def running_server(tmp_path: Path):
    port = _free_port()
    httpd = build_server("127.0.0.1", port, _ReportStore(tmp_path / "cache"))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    deadline = time.time() + 3.0
    while time.time() < deadline:
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    yield "http://127.0.0.1:%d" % port
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def test_optimize_escapes_the_db_query_parameter(running_server):
    """db_path is attacker-controlled and was interpolated into HTML raw."""
    payload = '<img src=x onerror=alert(1)>'
    url = running_server + "/optimize?db=" + urllib.parse.quote(payload, safe="")
    body = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
    assert payload not in body
    assert "&lt;img" in body


def test_optimize_escapes_script_payload(running_server):
    payload = '</p><script>alert(1)</script>'
    url = running_server + "/optimize?db=" + urllib.parse.quote(payload, safe="")
    body = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_optimize_still_reports_a_missing_store(running_server, tmp_path):
    missing = str(tmp_path / "nope.db")
    url = running_server + "/optimize?db=" + urllib.parse.quote(missing, safe="")
    body = urllib.request.urlopen(url, timeout=5).read().decode("utf-8")
    assert "No store found" in body
