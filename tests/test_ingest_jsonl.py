"""Tests for JSONL tail ingestion."""
from __future__ import annotations

import json
from pathlib import Path

from token_lens.ingest.jsonl import tail_jsonl
from token_lens.store import TraceStore


def test_tail_jsonl_ingests_existing_lines(tmp_path: Path):
    log = tmp_path / "req.jsonl"
    log.write_text(json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "usage": {"total_tokens": 5}}) + "\n")
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 1
    assert len(store.recent_traces()) == 1


def test_tail_jsonl_only_ingests_new_lines(tmp_path: Path):
    log = tmp_path / "req.jsonl"
    log.write_text(json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "usage": {"total_tokens": 5}}) + "\n")
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    tail_jsonl(str(log), store, source="generic", follow=False)
    with open(log, "a") as f:
        f.write(json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "yo"}], "usage": {"total_tokens": 3}}) + "\n")
    n2 = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n2 == 1
    assert len(store.recent_traces()) == 2


def test_tail_jsonl_skips_blank_and_invalid_lines(tmp_path: Path):
    log = tmp_path / "req.jsonl"
    log.write_text(
        "\n"
        + json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "a"}], "usage": {"total_tokens": 1}}) + "\n"
        + "not valid json\n"
        + "\n"
    )
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 1
    assert len(store.recent_traces()) == 1


def test_tail_jsonl_persists_offset(tmp_path: Path):
    log = tmp_path / "req.jsonl"
    log.write_text(json.dumps({"model": "gpt-4o", "messages": [], "usage": {"total_tokens": 5}}) + "\n")
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    tail_jsonl(str(log), store, source="generic", follow=False)
    offset_file = log.parent / (log.name + ".offset")
    assert offset_file.exists()
    assert int(offset_file.read_text()) > 0


def test_tail_jsonl_returns_zero_for_empty_file(tmp_path: Path):
    log = tmp_path / "req.jsonl"
    log.write_text("")
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 0


def _record(content: str, tokens: int) -> str:
    return json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": content}], "usage": {"total_tokens": tokens}}
    )


def test_tail_jsonl_defers_trailing_partial_line(tmp_path: Path):
    """A line still being written must not be consumed until it is complete."""
    log = tmp_path / "req.jsonl"
    full = _record("a", 1)
    whole_second = _record("b", 2)
    partial = whole_second[: len(whole_second) // 2]  # mid-JSON, no trailing newline
    log.write_text(full + "\n" + partial)

    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 1

    # The writer finishes the line; the record must still be ingested.
    with open(log, "a") as f:
        f.write(whole_second[len(partial) :] + "\n")
    n2 = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n2 == 1
    assert len(store.recent_traces()) == 2


def test_tail_jsonl_recovers_after_truncation(tmp_path: Path):
    """Log rotation truncates the file; the saved offset must not stick past EOF."""
    log = tmp_path / "req.jsonl"
    log.write_text(_record("x" * 200, 5) + "\n")
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 1

    # Rotated: replaced by a fresh, smaller file.
    log.write_text(_record("y", 3) + "\n")
    n2 = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n2 == 1
    assert len(store.recent_traces()) == 2


def test_tail_jsonl_offset_is_byte_exact_for_crlf(tmp_path: Path):
    """CRLF logs must not drift the byte offset (text-mode newline translation)."""
    log = tmp_path / "req.jsonl"
    log.write_bytes((_record("a", 1) + "\r\n" + _record("b", 2) + "\r\n").encode("utf-8"))
    db = tmp_path / "tl.db"
    store = TraceStore(str(db))
    n = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n == 2
    offset_file = log.parent / (log.name + ".offset")
    assert int(offset_file.read_text()) == log.stat().st_size

    # A further appended record is ingested exactly once, no phantom re-reads.
    with open(log, "ab") as f:
        f.write((_record("c", 3) + "\r\n").encode("utf-8"))
    n2 = tail_jsonl(str(log), store, source="generic", follow=False)
    assert n2 == 1
    assert int(offset_file.read_text()) == log.stat().st_size
