"""Dataset coverage measured on the exchange-time axis, including invalid tails."""
from .books import LocalBook
from .models import BookUpdate
from .reader import checked_replay


def data_quality(events, symbols, *, end_time_ns=None):
    books = {s: LocalBook(s) for s in sorted(symbols)}
    counts = {s: {"book": 0, "trade": 0, "ticker": 0} for s in books}
    invalid = {s: 0 for s in books}
    gaps = []
    start = previous = observed_end = None
    for event in checked_replay(events):
        if end_time_ns is not None and event.time_ns > end_time_ns:
            break
        if start is None:
            start = previous = event.time_ns
        for symbol, book in books.items():
            if not book.valid:
                invalid[symbol] += event.time_ns - previous
        previous = event.time_ns
        if event.payload is not None:
            observed_end = event.time_ns
        if event.kind in ("connected", "disconnected"):
            targets = books.values()
        elif isinstance(event.payload, BookUpdate):
            targets = (books[event.payload.symbol],)
        else:
            targets = ()
        for book in targets:
            n = len(book.gaps)
            if event.payload is None:
                book.invalidate(event.kind + " marker")
            else:
                book.apply(event.payload)
            for gap in book.gaps[n:]:
                gaps.append({"time_ns": event.time_ns, "symbol": book.symbol,
                             "reason": gap.reason, "previous_update_id": gap.previous_update_id,
                             "received_update_id": gap.received_update_id})
        if event.payload is not None:
            counts[event.payload.symbol][event.kind] += 1
    end = end_time_ns if end_time_ns is not None else previous
    if previous is not None:
        if end < previous:
            raise ValueError("quality horizon precedes input")
        for s, book in books.items():
            if not book.valid:
                invalid[s] += end - previous
    return {"schema_version": 1, "start_ns": start, "end_ns": end, "observed_end_ns": observed_end,
            "symbols": {s: {"counts": counts[s], "invalid_ns": invalid[s],
                            "crossed_count": b.crossed_count} for s, b in books.items()},
            "gaps": gaps}
