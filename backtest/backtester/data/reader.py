from __future__ import annotations

import gzip
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence

from .models import BookUpdate, NormalizedEvent, Trade, Ticker
from .parser import Instrument, NormalizationError, checked_integer, parse_record


@dataclass(frozen=True, slots=True)
class RawRecord:
    recv_ns: int
    message: str | bytes
    source: tuple[int, int]
    session_order: int | None = None


@dataclass(slots=True)
class ReplayDiagnostics:
    duplicates: int = 0
    implicit_closes: int = 0
    ignored: Counter = field(default_factory=Counter)


def _physical_records(path: str | Path, *, max_line_bytes: int = 8_000_000) -> Iterator[tuple[int, int, str]]:
    with gzip.open(path, "rt", encoding="utf-8") as source:
        line_no = 0
        while True:
            line = source.readline(max_line_bytes + 1)
            if not line:
                break
            line_no += 1
            if len(line.encode("utf-8")) > max_line_bytes:
                raise ValueError(f"{path}:{line_no}: record byte limit exceeded")
            try:
                recv, separator, message = line.rstrip("\n").partition("\t")
                if not separator or not recv.isdecimal():
                    raise ValueError("invalid recorder framing")
                yield line_no, checked_integer(int(recv), label="recv_ns"), message
            except ValueError as exc:
                raise ValueError(f"{path}:{line_no}: {exc}") from exc


def iter_records(path: str | Path) -> Iterator[tuple[int, str]]:
    for _, recv, message in _physical_records(path):
        yield recv, message


def normalize_records(records: Iterable[RawRecord], instruments: dict[str, Instrument], *,
                      sessions: Sequence[str] | None = None, initial_session: str | None = None,
                      diagnostics: ReplayDiagnostics | None = None, schema_version: int = 1,
                      select_instruments: bool = False,
                      max_records: int = 1_000_000, max_events: int = 2_000_000,
                      max_input_bytes: int = 256_000_000) -> tuple[NormalizedEvent, ...]:
    """Validate the whole offline dataset, reconstruct sessions, then sort once.

    Explicit sessions require membership on every record. Overlapping physical
    copies must already map to the same logical source coordinate and session.
    Otherwise recorder order defines sessions; clipped input requires initial_session.
    With instrument selection, public topics outside the selected metadata and
    markers from sessions without selected events are omitted.
    """
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise ValueError("unsupported schema_version")
    diag = diagnostics if diagnostics is not None else ReplayDiagnostics()
    if sessions is not None and (not sessions or len(set(sessions)) != len(sessions)
                                 or any(not isinstance(s, str) or not s for s in sessions)):
        raise ValueError("sessions must have unique nonempty IDs")
    session_ids = list(sessions) if sessions is not None else ([initial_session] if initial_session else [])
    current = 0 if initial_session else None
    parsed = []
    logical = {}
    previous_source = None
    closed = set()
    bounded = []
    total_bytes = 0
    for record in records:
        total_bytes += len(record.message.encode("utf-8") if isinstance(record.message, str) else record.message)
        if len(bounded) >= max_records or total_bytes > max_input_bytes:
            raise ValueError("normalization input limit exceeded; select a smaller dataset or raise explicit limits")
        bounded.append(record)
    for record in sorted(bounded, key=lambda r: r.source):
        source = record.source
        if (len(source) != 2 or type(source[0]) is not int or source[0] < 0
                or type(source[1]) is not int or source[1] < 1):
            raise ValueError("invalid logical source coordinate")
        if source in logical:
            old = logical[source]
            if (record.recv_ns, record.message, record.session_order) != (old.recv_ns, old.message, old.session_order):
                raise NormalizationError("conflicting_duplicate", source)
            # Parse copies too, but do not reconstruct an extra connection boundary.
            diag.duplicates += len(parse_record(record.recv_ns, record.message, instruments, schema_version=schema_version,
                                                    select_instruments=select_instruments))
            continue
        logical[source] = record
        try:
            events = parse_record(record.recv_ns, record.message, instruments, source[1] - 1,
                                  schema_version=schema_version, select_instruments=select_instruments)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise NormalizationError(getattr(exc, "code", "malformed_message"), source, str(exc)) from exc
        if not events:
            import json
            raw = json.loads(record.message)
            diag.ignored[str(raw.get("topic", raw.get("op", "other")))] += 1
        kind = events[0].kind if events else None
        if sessions is not None:
            order = record.session_order
            if type(order) is not int or not 0 <= order < len(session_ids):
                raise NormalizationError("missing_session_mapping", source)
            if previous_source is not None and order < previous_source:
                raise NormalizationError("ambiguous_session_mapping", source)
            if current is not None and order != current and current not in closed:
                diag.implicit_closes += 1
            current = order
            previous_source = order
        elif kind == "connected":
            if current is not None:
                diag.implicit_closes += 1
            current = len(session_ids)
            session_ids.append(f"s{current}")
        elif current is None:
            raise NormalizationError("missing_initial_session", source)
        assert current is not None
        if current in closed:
            raise NormalizationError("closed_session", source)
        for event in events:
            if len(parsed) >= max_events:
                raise ValueError("normalization event limit exceeded")
            parsed.append(replace(event, file_order=source[0], line_no=source[1],
                                  session_order=current, session_id=session_ids[current]))
        if kind == "disconnected":
            closed.add(current)
            if sessions is None:
                current = None

    # Epochs are a source-order property. Snapshot copies must disappear first.
    seen_snapshots, seen, epochs, book_times = {}, {}, {}, {}
    retained = []
    for event in parsed:
        payload = event.payload
        source = (event.file_order, event.line_no)
        if isinstance(payload, BookUpdate):
            topic_key = (event.session_id, payload.topic)
            if payload.is_snapshot:
                snap_key = (*topic_key, event.time_ns, payload.update_id, payload.sequence)
                if snap_key in seen_snapshots:
                    if seen_snapshots[snap_key] != payload:
                        raise NormalizationError("conflicting_duplicate", source)
                    diag.duplicates += 1
                    continue
                seen_snapshots[snap_key] = payload
                epochs[topic_key] = epochs.get(topic_key, 0) + 1
            payload = replace(payload, reset_epoch=epochs.get(topic_key, 0))
            event = replace(event, payload=payload)
            identity = (event.session_id, payload.topic, payload.reset_epoch,
                        payload.update_id, payload.sequence, payload.is_snapshot)
        elif isinstance(payload, Trade):
            identity = (event.session_id, payload.symbol, payload.trade_id)
        elif isinstance(payload, Ticker):
            identity = (event.session_id, "ticker", payload.symbol, payload.sequence, payload.is_snapshot)
        else:
            identity = (event.session_id, event.kind)
        economic = (event.time_ns, event.payload)
        if identity in seen:
            if seen[identity] != economic:
                raise NormalizationError("conflicting_duplicate", source)
            diag.duplicates += 1
            continue
        seen[identity] = economic
        if isinstance(payload, BookUpdate):
            key = (event.session_id, payload.symbol)
            if event.time_ns < book_times.get(key, 0):
                raise NormalizationError("book_time_regression", source)
            book_times[key] = event.time_ns
        retained.append(event)
    bounds = {}
    for order in range(len(session_ids)):
        members = [e for e in retained if e.session_order == order]
        times = [e.time_ns for e in members if e.payload is not None]
        if not times:
            if members and not select_instruments:
                raise NormalizationError("unanchored_session", (members[0].file_order, members[0].line_no))
            continue
        bounds[order] = (min(times), max(times))
    previous_max = 0
    for order, (start, end) in bounds.items():
        if start < previous_max:
            event = next(e for e in retained if e.session_order == order)
            raise NormalizationError("session_time_overlap", (event.file_order, event.line_no))
        previous_max = end
    anchored = [replace(e, time_ns=bounds[e.session_order][0 if e.kind == "connected" else 1])
                if e.payload is None else e for e in retained if e.session_order in bounds]
    result = tuple(sorted(anchored, key=lambda e: e.key))
    if len({e.key for e in result}) != len(result):
        raise ValueError("nonunique event key")
    return result


def iter_events(path: str | Path, instruments: dict[str, Instrument], **kwargs) -> Iterator[NormalizedEvent]:
    yield from iter_merged_events([path], instruments, **kwargs)


def iter_merged_events(paths: Sequence[str | Path], instruments: dict[str, Instrument], *,
                       sessions: Sequence[str] | None = None, initial_session: str | None = None,
                       source_mapping: Mapping[tuple[int, int], tuple[int, int, int]] | None = None,
                       diagnostics: ReplayDiagnostics | None = None, schema_version: int = 1,
                       select_instruments: bool = False,
                       max_records: int = 1_000_000, max_events: int = 2_000_000,
                       max_input_bytes: int = 256_000_000,
                       max_line_bytes: int = 8_000_000) -> Iterator[NormalizedEvent]:
    """Paths are manifest order. Mapping values are logical file, line, session."""
    def records():
        for file_order, path in enumerate(paths):
            for line, recv, message in _physical_records(path, max_line_bytes=max_line_bytes):
                if source_mapping is not None:
                    if (file_order, line) not in source_mapping:
                        raise NormalizationError("missing_source_mapping", (file_order, line))
                    logical_file, logical_line, order = source_mapping[file_order, line]
                    yield RawRecord(recv, message, (logical_file, logical_line), order)
                else:
                    yield RawRecord(recv, message, (file_order, line))
    yield from normalize_records(records(), instruments, sessions=sessions,
                                 initial_session=initial_session, diagnostics=diagnostics,
                                 select_instruments=select_instruments, schema_version=schema_version, max_records=max_records,
                                 max_events=max_events, max_input_bytes=max_input_bytes)


def checked_replay(events: Iterable[NormalizedEvent]) -> Iterator[NormalizedEvent]:
    """Streaming guard for consumers of an already normalized dataset."""
    previous = None
    for event in events:
        if previous is not None and event.key < previous:
            raise NormalizationError("late_event", (event.file_order, event.line_no))
        previous = event.key
        yield event
