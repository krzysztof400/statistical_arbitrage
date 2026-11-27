from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..data.books import LocalBook

Side = Literal["Buy", "Sell"]
OrderType = Literal["Limit", "Market", "IOC", "FOK", "PostOnly"]
Liquidity = Literal["maker", "taker"]


@dataclass(frozen=True, slots=True)
class Order:
    order_id: str
    symbol: str
    side: Side
    quantity: int
    order_type: OrderType
    price: int | None = None
    reduce_only: bool = False

    def __post_init__(self) -> None:
        if self.quantity <= 0:
            raise ValueError("order quantity must be positive")
        if self.order_type in {"Limit", "IOC", "FOK", "PostOnly"} and self.price is None:
            raise ValueError(f"{self.order_type} orders require a price")
        if self.order_type == "Market" and self.price is not None:
            raise ValueError("market orders cannot have a price")


@dataclass(frozen=True, slots=True)
class Fill:
    order_id: str
    symbol: str
    side: Side
    price: int
    quantity: int
    liquidity: Liquidity = "taker"


@dataclass(frozen=True, slots=True)
class MatchResult:
    fills: tuple[Fill, ...]
    remaining: int
    rejected: bool = False
    reason: str | None = None


class TakerMatcher:
    def __init__(self, *, shadow_consumption: bool = True) -> None:
        self.shadow_consumption = shadow_consumption
        self._shadow: dict[tuple[str, str, int], int] = {}

    def reset_shadow(self, symbol: str | None = None) -> None:
        if symbol is None:
            self._shadow.clear()
            return
        self._shadow = {key: value for key, value in self._shadow.items() if key[0] != symbol}

    def reset_levels(self, symbol: str, bids: tuple, asks: tuple) -> None:
        for side, levels in (("Sell", bids), ("Buy", asks)):
            for price, _ in levels:
                self._shadow.pop((symbol, side, price), None)

    def execute(self, order: Order, book: LocalBook) -> MatchResult:
        result = self.match(order, book)
        self.consume(result.fills)
        return result

    def consume(self, fills: tuple[Fill, ...]) -> None:
        if self.shadow_consumption:
            for fill in fills:
                key = (fill.symbol, fill.side, fill.price)
                self._shadow[key] = self._shadow.get(key, 0) + fill.quantity

    def match(self, order: Order, book: LocalBook) -> MatchResult:
        """Plan fills against available depth without consuming it."""
        if order.symbol != book.symbol:
            raise ValueError(f"order symbol {order.symbol} does not match book {book.symbol}")
        if not book.valid:
            return MatchResult((), order.quantity, True, "book is invalid")
        if order.order_type == "PostOnly" and self._would_cross(order, book):
            return MatchResult((), order.quantity, True, "post-only order would cross")
        if order.order_type == "PostOnly":
            return MatchResult((), order.quantity)
        levels = self._levels(order, book)
        available = sum(self._available(order, price, size) for price, size in levels)
        if order.order_type == "FOK" and available < order.quantity:
            return MatchResult((), order.quantity, True, "insufficient liquidity for FOK")
        remaining = order.quantity
        fills: list[Fill] = []
        for price, size in levels:
            quantity = min(remaining, self._available(order, price, size))
            if quantity <= 0:
                continue
            fills.append(Fill(order.order_id, order.symbol, order.side, price, quantity))
            remaining -= quantity
            if remaining == 0:
                break
        if order.order_type in {"Market", "IOC", "FOK"} or order.order_type == "Limit":
            return MatchResult(tuple(fills), remaining)
        return MatchResult((), order.quantity, True, "unsupported order type")

    def _available(self, order: Order, price: int, size: int) -> int:
        key = (order.symbol, order.side, price)
        return max(0, size - self._shadow.get(key, 0))

    @staticmethod
    def _would_cross(order: Order, book: LocalBook) -> bool:
        if order.price is None:
            return True
        if order.side == "Buy":
            return book.best_ask is not None and order.price >= book.best_ask
        return book.best_bid is not None and order.price <= book.best_bid

    def _levels(self, order: Order, book: LocalBook) -> list[tuple[int, int]]:
        if order.side == "Buy":
            levels = sorted(book.asks.items())
            if order.price is not None:
                levels = [(price, size) for price, size in levels if price <= order.price]
        else:
            levels = sorted(book.bids.items(), reverse=True)
            if order.price is not None:
                levels = [(price, size) for price, size in levels if price >= order.price]
        return levels
