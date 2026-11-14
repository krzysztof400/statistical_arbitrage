from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..core.matching import Fill, Order
from ..core.lifecycle import CommandReject, OrderUpdate
from ..data.books import LocalBook
from ..data.models import Trade


@dataclass(frozen=True, slots=True)
class BookView:
    symbol: str
    bids: tuple[tuple[int, int], ...]
    asks: tuple[tuple[int, int], ...]
    valid: bool

    @classmethod
    def from_book(cls, book: LocalBook) -> BookView:
        return cls(book.symbol, tuple(sorted(book.bids.items(), reverse=True)), tuple(sorted(book.asks.items())), book.valid)

    @property
    def best_bid(self) -> int | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> int | None:
        return self.asks[0][0] if self.asks else None


class Gateway(Protocol):
    def send_order(self, order: Order) -> None: ...

    def cancel_order(self, order_id: str) -> None: ...

    def amend_order(self, order_id: str, *, quantity: int | None = None, price: int | None = None) -> None: ...

    def set_timer(self, timer_id: str, time_ns: int) -> None: ...

    def now(self) -> int: ...


@dataclass(slots=True)
class StrategyContext:
    gateway: Gateway


class Strategy(Protocol):
    def on_start(self, ctx: StrategyContext) -> None: ...

    def on_book(self, symbol: str, book: BookView) -> None: ...

    def on_trade(self, trade: Trade) -> None: ...

    def on_order_update(self, order: OrderUpdate | CommandReject) -> None: ...

    def on_fill(self, fill: Fill) -> None: ...

    def on_timer(self, timer_id: str) -> None: ...

    def on_end(self, ctx: StrategyContext) -> None: ...
