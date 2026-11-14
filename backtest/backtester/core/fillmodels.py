from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .matching import Fill, Order, Side

FillModelName = Literal["optimistic", "trade_through", "queue"]


@dataclass(slots=True)
class RestingOrder:
    order: Order
    remaining: int
    queue_ahead: Fraction = Fraction(0)


class MakerFillModel:
    name: FillModelName

    def on_book(self, order: RestingOrder, best_bid: int | None, best_ask: int | None) -> tuple[Fill, ...]:
        return ()

    def on_trade(self, order: RestingOrder, trade_side: Side, price: int, quantity: int) -> tuple[Fill, ...]:
        return ()


class OptimisticFillModel(MakerFillModel):
    name: FillModelName = "optimistic"

    def on_book(self, order: RestingOrder, best_bid: int | None, best_ask: int | None) -> tuple[Fill, ...]:
        price = order.order.price
        if price is None or order.remaining <= 0:
            return ()
        reached = (order.order.side == "Buy" and best_ask is not None and best_ask <= price) or (order.order.side == "Sell" and best_bid is not None and best_bid >= price)
        if not reached:
            return ()
        fill = Fill(order.order.order_id, order.order.symbol, order.order.side, price, order.remaining, "maker")
        order.remaining = 0
        return (fill,)


class TradeThroughFillModel(MakerFillModel):
    name: FillModelName = "trade_through"

    def on_trade(self, order: RestingOrder, trade_side: Side, price: int, quantity: int) -> tuple[Fill, ...]:
        limit = order.order.price
        if limit is None or order.remaining <= 0:
            return ()
        through = (order.order.side == "Buy" and trade_side == "Sell" and price < limit) or (order.order.side == "Sell" and trade_side == "Buy" and price > limit)
        if not through:
            return ()
        quantity = min(quantity, order.remaining)
        order.remaining -= quantity
        return (Fill(order.order.order_id, order.order.symbol, order.order.side, limit, quantity, "maker"),)


class QueueFillModel(MakerFillModel):
    name: FillModelName = "queue"

    def __init__(self, queue_pessimism: float = 1.0) -> None:
        self.queue_pessimism = Fraction(str(queue_pessimism))
        if self.queue_pessimism < 0:
            raise ValueError("queue_pessimism must be non-negative")

    def on_trade(self, order: RestingOrder, trade_side: Side, price: int, quantity: int) -> tuple[Fill, ...]:
        limit = order.order.price
        if limit is None or order.remaining <= 0 or price != limit:
            return ()
        if (order.order.side == "Buy" and trade_side != "Sell" or
                order.order.side == "Sell" and trade_side != "Buy"):
            return ()
        excess = max(Fraction(0), quantity - order.queue_ahead)
        order.queue_ahead = max(Fraction(0), order.queue_ahead - quantity)
        quantity = min(excess.numerator // excess.denominator, order.remaining)
        if not quantity:
            return ()
        order.remaining -= quantity
        return (Fill(order.order.order_id, order.order.symbol, order.order.side, limit, quantity, "maker"),)


def create_fill_model(name: FillModelName, *, queue_pessimism: float = 1.0) -> MakerFillModel:
    if name == "optimistic":
        return OptimisticFillModel()
    if name == "trade_through":
        return TradeThroughFillModel()
    if name == "queue":
        return QueueFillModel(queue_pessimism)
    raise ValueError(f"unknown fill model: {name}")
