from __future__ import annotations

from dataclasses import dataclass

from .models import BookUpdate


@dataclass(frozen=True, slots=True)
class BookGap:
    symbol: str
    previous_update_id: int | None
    received_update_id: int
    reason: str


class LocalBook:
    """Atomic L2 reconstruction; invalid state exposes no executable levels."""

    def __init__(self, symbol: str, *, continuity: str = "monotonic_ids") -> None:
        if continuity not in ("monotonic_ids", "strict_consecutive"):
            raise ValueError("unknown continuity policy")
        self.symbol, self.continuity = symbol, continuity
        self.bids: dict[int, int] = {}
        self.asks: dict[int, int] = {}
        self.last_update_id: int | None = None
        self.last_sequence: int | None = None
        self.valid = False
        self.crossed_count = 0
        self.gaps: list[BookGap] = []

    def invalidate(self, reason: str, received_update_id: int | None = None) -> None:
        self.valid = False
        self.bids.clear()
        self.asks.clear()
        self.gaps.append(BookGap(self.symbol, self.last_update_id,
                                 received_update_id if received_update_id is not None else self.last_update_id or 0, reason))

    def apply(self, update: BookUpdate) -> bool:
        if update.symbol != self.symbol:
            raise ValueError(f"expected {self.symbol}, got {update.symbol}")
        snapshot = update.is_snapshot or update.update_id == 1
        if not snapshot and not self.valid:
            return False
        if not snapshot:
            if (update.update_id <= self.last_update_id or update.sequence <= self.last_sequence
                    or (self.continuity == "strict_consecutive" and update.update_id != self.last_update_id + 1)):
                self.invalidate("id_regression" if self.continuity == "monotonic_ids" else "update_gap", update.update_id)
                return False
        bids, asks = ({}, {}) if snapshot else (self.bids.copy(), self.asks.copy())
        for levels, target in ((update.bids, bids), (update.asks, asks)):
            if len({p for p, _ in levels}) != len(levels) or any(p <= 0 or q < 0 for p, q in levels):
                self.invalidate("malformed_book", update.update_id)
                return False
            for price, size in levels:
                if size:
                    target[price] = size
                else:
                    target.pop(price, None)
        if not bids or not asks or max(bids) >= min(asks):
            crossed = bool(bids and asks and max(bids) >= min(asks))
            self.crossed_count += int(crossed)
            self.invalidate("crossed_book" if crossed else "empty_side", update.update_id)
            return False
        self.bids, self.asks = bids, asks
        self.last_update_id, self.last_sequence = update.update_id, update.sequence
        self.valid = True
        return True

    @property
    def best_bid(self) -> int | None:
        return max(self.bids) if self.valid and self.bids else None

    @property
    def best_ask(self) -> int | None:
        return min(self.asks) if self.valid and self.asks else None
