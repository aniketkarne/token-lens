"""Tail a JSONL log file and ingest new lines into the TraceStore."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ..store import TraceStore
from .normalize import normalize


def _read_offset(offset_path):
    if not offset_path.exists():
        return 0
    try:
        return int(offset_path.read_text().strip())
    except (ValueError, OSError):
        return 0


def _write_offset_atomic(offset_path, offset):
    tmp = offset_path.with_suffix(offset_path.suffix + ".tmp")
    tmp.write_text(str(int(offset)), encoding="utf-8")
    os.replace(tmp, offset_path)


def tail_jsonl(path, store, source="generic", follow=False, offset_path=None):
    """Ingest newline-terminated records from ``path`` into ``store``.

    The saved byte offset is only advanced past complete (newline-terminated)
    lines, so a line that is still being written is picked up on the next pass
    instead of being consumed half-finished and lost. If the file shrank
    (log rotation / truncation), the offset restarts from the beginning of the
    new file. Note that rotation to a *larger* file in the same path is not
    detectable from size alone and is not handled.
    """
    p = Path(path)
    if not p.exists():
        return 0

    op = Path(offset_path) if offset_path else p.with_suffix(p.suffix + ".offset")
    inserted = 0

    def _ingest_pass():
        nonlocal inserted
        count = 0
        start_offset = _read_offset(op)
        with p.open("rb") as fh:
            # Binary mode keeps byte offsets and byte counting exact (CRLF
            # logs do not drift the checkpoint under universal newlines).
            fh.seek(0, os.SEEK_END)
            if fh.tell() < start_offset:
                # Truncated or rotated: the checkpoint points past EOF.
                start_offset = 0
            fh.seek(start_offset)
            current_offset = start_offset
            for raw in fh:
                if not raw.endswith(b"\n"):
                    # Partial trailing line: writer is mid-record. Leave it
                    # (and the offset) untouched for the next pass.
                    break
                current_offset += len(raw)
                line = raw[:-1].rstrip(b"\r").decode("utf-8", errors="replace")
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    print("warning: skipping invalid JSON line in " + str(p), file=sys.stderr)
                    continue
                trace = normalize(payload, source=source)
                store.insert_trace(trace)
                count += 1
            _write_offset_atomic(op, current_offset)
        inserted += count
        return count

    _ingest_pass()

    if follow:
        try:
            while True:
                time.sleep(1.0)
                _ingest_pass()
        except KeyboardInterrupt:
            pass

    return inserted


__all__ = ["tail_jsonl"]
