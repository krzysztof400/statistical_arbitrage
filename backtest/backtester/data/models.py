from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


EventKind = Literal["book", "trade", "connected", "disconnected"]


@dataclass(frozen=True, slots=True)
class BookUpdate:
    symbol: str
    update_id: int
    sequence: int | None
    is_snapshot: bool
    bids: tuple[tuple[int, int], ...]
    asks: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class Trade:
    symbol: str
    trade_time_ns: int
    side: str
    price: int
    quantity: int
    trade_id: str


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    recv_ns: int
    time_ns: int
    kind: EventKind
    ordinal: int
    payload: BookUpdate | Trade | None = None
