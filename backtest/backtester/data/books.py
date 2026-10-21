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
    """Reconstruct one symbol's L2 book and expose explicit validity diagnostics."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.bids: dict[int, int] = {}
        self.asks: dict[int, int] = {}
        self.last_update_id: int | None = None
        self.valid = False
        self.crossed_count = 0
        self.gaps: list[BookGap] = []

    def invalidate(self, reason: str) -> None:
        self.valid = False
        self.gaps.append(BookGap(self.symbol, self.last_update_id, self.last_update_id or 0, reason))

    def apply(self, update: BookUpdate) -> bool:
        if update.symbol != self.symbol:
            raise ValueError(f"expected {self.symbol}, got {update.symbol}")
        if update.is_snapshot:
            self.bids.clear()
            self.asks.clear()
            self._apply_levels(update)
            self.last_update_id = update.update_id
            self.valid = True
        elif not self.valid:
            return False
        else:
            expected = (self.last_update_id or 0) + 1
            if update.update_id != expected:
                self.gaps.append(BookGap(self.symbol, self.last_update_id, update.update_id, "update gap"))
                self.valid = False
                return False
            self._apply_levels(update)
            self.last_update_id = update.update_id
        if self.best_bid is not None and self.best_ask is not None and self.best_bid >= self.best_ask:
            self.crossed_count += 1
        return True

    def _apply_levels(self, update: BookUpdate) -> None:
        for price, size in update.bids:
            if size == 0:
                self.bids.pop(price, None)
            else:
                self.bids[price] = size
        for price, size in update.asks:
            if size == 0:
                self.asks.pop(price, None)
            else:
                self.asks[price] = size

    @property
    def best_bid(self) -> int | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> int | None:
        return min(self.asks) if self.asks else None
