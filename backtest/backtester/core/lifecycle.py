"""Validated order lifecycle shared by simulator frontends (internal, not wire)."""
from __future__ import annotations

from dataclasses import dataclass, replace

from .exchange import TakerExchange
from .fillmodels import RestingOrder
from .matching import Fill, Order


@dataclass(frozen=True, slots=True)
class OrderUpdate:
    order: Order
    status: str
    filled: int
    remaining: int
    time_ns: int
    action: str = "create"
    accepted: bool = True
    reason: str | None = None
    ret_code: int | None = None

    @property
    def order_id(self) -> str:
        return self.order.order_id


@dataclass(frozen=True, slots=True)
class CommandReject:
    order_id: str
    action: str
    time_ns: int
    reason: str
    accepted: bool = False


class OrderExchange(TakerExchange):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.orders: dict[str, OrderUpdate] = {}
        self.resting: dict[str, RestingOrder] = {}

    def _failure(self, order: Order, now: int, reason: str, action: str = "create",
                 code: int | None = None) -> OrderUpdate:
        old = self.orders.get(order.order_id)
        return OrderUpdate(order, old.status if old else "Rejected", old.filled if old else 0,
                           old.remaining if old else order.quantity, now, action, False, reason, code)

    def _reduce_check(self, order: Order, *, exclude: str | None = None) -> bool:
        if not order.reduce_only:
            return True
        position = self.account.snapshot(order.symbol).position
        reserved = sum(r.remaining for key, r in self.resting.items()
                       if key != exclude and r.order.symbol == order.symbol and r.order.reduce_only)
        return (position > 0 and order.side == "Sell" or position < 0 and order.side == "Buy") and order.quantity <= abs(position) - reserved

    def place(self, order: Order, now: int) -> tuple[OrderUpdate | Fill, ...]:
        if order.order_id in self.orders:
            return (self._failure(order, now, "duplicate order ID"),)
        if order.symbol in self.account.instruments and not self._reduce_check(order):
            update = self._failure(order, now, "reduce-only exceeds available position")
            self.orders[order.order_id] = update
            return (update,)
        result = self.submit(order, now)
        if not result.accepted:
            update = self._failure(order, now, result.ret_msg or "rejected", code=result.ret_code)
            self.orders[order.order_id] = update
            return (update,)
        ack = OrderUpdate(order, "New", 0, order.quantity, now)
        filled = sum(fill.quantity for fill in result.fills)
        status = ("Filled" if not result.remaining else
                  "Cancelled" if order.order_type in ("Market", "IOC", "FOK") else
                  "PartiallyFilled" if filled else "New")
        final = OrderUpdate(order, status, filled, result.remaining, now)
        self.orders[order.order_id] = final
        if result.remaining and order.order_type in ("Limit", "PostOnly"):
            self.resting[order.order_id] = RestingOrder(order, result.remaining)
        return (ack, *result.fills, final) if final != ack else (ack,)

    def cancel(self, order_id: str, now: int, *, reason: str = "cancel", internal: bool = False) -> tuple[OrderUpdate, ...]:
        old = self.orders.get(order_id)
        if old is None:
            # Unknown commands have no fabricated symbol/order payload.
            return (CommandReject(order_id, "cancel", now, "unknown order"),)
        if not internal and self.rate_limiter and not self.rate_limiter.allow("order", now):
            return (self._failure(old.order, now, "Too many visits", "cancel", 10006),)
        if order_id not in self.resting:
            return (self._failure(old.order, now, "order is terminal", "cancel"),)
        del self.resting[order_id]
        update = replace(old, status="Cancelled", time_ns=now, action="cancel", reason=reason)
        self.orders[order_id] = update
        return (update,)

    def amend(self, order_id: str, now: int, *, quantity: int | None = None,
              price: int | None = None) -> tuple[OrderUpdate | Fill, ...]:
        old = self.orders.get(order_id)
        if old is None:
            return (CommandReject(order_id, "amend", now, "unknown order"),)
        if self.rate_limiter and not self.rate_limiter.allow("order", now):
            return (self._failure(old.order, now, "Too many visits", "amend", 10006),)
        if order_id not in self.resting:
            return (self._failure(old.order, now, "order is terminal", "amend"),)
        try:
            replacement = replace(old.order, quantity=old.order.quantity if quantity is None else quantity,
                                  price=old.order.price if price is None else price)
            validation = self.validator.validate(replacement)
            if not validation.accepted:
                raise ValueError(validation.ret_msg)
            if replacement.quantity <= old.filled:
                raise ValueError("amend total must exceed filled quantity")
            residual = replace(replacement, quantity=replacement.quantity - old.filled)
            if not self._reduce_check(residual, exclude=order_id):
                raise ValueError("reduce-only exceeds available position")
            # Validate first; failed replacement leaves original state/liquidity intact.
            book = self.books[replacement.symbol]
            if not book.valid:
                raise ValueError("book is invalid")
            if replacement.order_type == "PostOnly" and self.matcher._would_cross(replacement, book):
                raise ValueError("post-only order would cross")
        except ValueError as exc:
            return (self._failure(old.order, now, str(exc), "amend"),)
        result = self.matcher.execute(residual, book)
        for fill in result.fills:
            self.account.apply_fill(fill)
        del self.resting[order_id]
        filled = old.filled + sum(f.quantity for f in result.fills)
        update = OrderUpdate(replacement, "Filled" if not result.remaining else
                             "PartiallyFilled" if filled else "New", filled, result.remaining, now, "amend")
        self.orders[order_id] = update
        if result.remaining:
            self.resting[order_id] = RestingOrder(replacement, result.remaining)
        return (*result.fills, update)

    def close(self, now: int, reason: str = "end of data") -> tuple[OrderUpdate, ...]:
        return tuple(update for key in tuple(self.resting)
                     for update in self.cancel(key, now, reason=reason, internal=True))
