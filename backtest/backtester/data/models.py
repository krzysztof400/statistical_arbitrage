from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

EventKind = Literal["book", "trade", "connected", "disconnected", "ticker"]


@dataclass(frozen=True, slots=True)
class BookUpdate:
    symbol: str
    update_id: int
    sequence: int
    is_snapshot: bool
    bids: tuple[tuple[int, int], ...]
    asks: tuple[tuple[int, int], ...]
    topic: str = ""
    reset_epoch: int = 0


@dataclass(frozen=True, slots=True)
class Trade:
    symbol: str
    trade_time_ns: int
    side: str
    price: int
    quantity: int
    trade_id: str


@dataclass(frozen=True, slots=True)
class Ticker:
    symbol: str
    sequence: int
    is_snapshot: bool
    mark_price: Fraction | None = None
    funding_rate: Fraction | None = None
    next_funding_ns: int | None = None


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    recv_ns: int
    time_ns: int
    kind: EventKind
    ordinal: int
    payload: BookUpdate | Trade | Ticker | None = None
    time_source: str = ""
    session_order: int = 0
    session_id: str = "s0"
    file_order: int = 0
    line_no: int = 1
    item_index: int = 0

    @property
    def key(self) -> tuple[int, int, int, int, int, int]:
        priority = {"connected": 0, "trade": 1, "book": 2, "ticker": 3, "disconnected": 4}
        return (self.time_ns, self.session_order, priority[self.kind],
                self.file_order, self.line_no, self.item_index)
