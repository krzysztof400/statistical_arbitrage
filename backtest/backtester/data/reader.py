from __future__ import annotations

import gzip
import heapq
from pathlib import Path
from typing import Iterator, Sequence

from .models import NormalizedEvent
from .parser import Instrument, parse_message


def iter_records(path: str | Path) -> Iterator[tuple[int, str]]:
    """Stream concatenated gzip members produced by the recorder."""
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for line_number, line in enumerate(source):
            line = line.rstrip("\n")
            if not line:
                continue
            recv_ns_text, separator, message = line.partition("\t")
            if not separator:
                raise ValueError(f"{path}:{line_number + 1}: missing tab separator")
            yield int(recv_ns_text), message


def iter_events(path: str | Path, instruments: dict[str, Instrument]) -> Iterator[NormalizedEvent]:
    for ordinal, (recv_ns, message) in enumerate(iter_records(path)):
        yield from parse_message(recv_ns, message, instruments, ordinal)


def iter_merged_events(paths: Sequence[str | Path], instruments: dict[str, Instrument]) -> Iterator[NormalizedEvent]:
    """K-way merge normalized files by exchange time with deterministic ties."""
    streams = [iter_events(path, instruments) for path in paths]
    heap: list[tuple[tuple[int, int, int, int], int, NormalizedEvent]] = []
    for file_order, stream in enumerate(streams):
        try:
            event = next(stream)
        except StopIteration:
            continue
        heapq.heappush(heap, (_sort_key(event, file_order), file_order, event))
    seen: set[tuple[object, ...]] = set()
    while heap:
        _, file_order, event = heapq.heappop(heap)
        identity = _event_identity(event)
        if identity not in seen:
            seen.add(identity)
            yield event
        try:
            next_event = next(streams[file_order])
        except StopIteration:
            continue
        heapq.heappush(heap, (_sort_key(next_event, file_order), file_order, next_event))


def _sort_key(event: NormalizedEvent, file_order: int) -> tuple[int, int, int, int]:
    kind_order = {"trade": 0, "book": 1, "connected": 2, "disconnected": 3}.get(event.kind, 99)
    return event.time_ns, kind_order, file_order, event.ordinal


def _event_identity(event: NormalizedEvent) -> tuple[object, ...]:
    payload = event.payload
    if payload is None:
        payload_key: object = None
    elif hasattr(payload, "trade_id"):
        payload_key = (payload.symbol, payload.trade_id)
    elif hasattr(payload, "update_id"):
        payload_key = (payload.symbol, payload.update_id, payload.is_snapshot)
    else:
        payload_key = repr(payload)
    return event.kind, event.time_ns, payload_key
