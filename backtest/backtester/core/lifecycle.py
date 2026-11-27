"""Validated order lifecycle shared by simulator frontends (internal, not wire)."""
from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction

from ..data.models import BookUpdate, Trade
from .exchange import TakerExchange
from .fillmodels import RestingOrder, create_fill_model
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
    ret_code: int | None = None


class OrderExchange(TakerExchange):
    def __init__(self, *args, fill_model: str = "trade_through", queue_pessimism=1,
                 cancellation_rule: str = "behind_us", **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fill_model = create_fill_model(fill_model, queue_pessimism=queue_pessimism)
        if cancellation_rule not in ("behind_us", "ahead_of_us", "proportional"):
            raise ValueError("unknown queue cancellation rule")
        self.cancellation_rule = cancellation_rule
        self.risk = None
        self._traded = {}
        self.orders: dict[str, OrderUpdate] = {}
        self.resting: dict[str, RestingOrder] = {}

    def _failure(self, order: Order, now: int, reason: str, action: str = "create",
                 code: int | None = None) -> OrderUpdate:
        old = self.orders.get(order.order_id)
        return OrderUpdate(old.order if old else order, old.status if old else "Rejected", old.filled if old else 0,
                           old.remaining if old else order.quantity, now, action, False, reason, code)

    def _reduce_check(self, order: Order, *, exclude: str | None = None) -> bool:
        if not order.reduce_only:
            return True
        position = self.account.snapshot(order.symbol).position
        reserved = sum(r.remaining for key, r in self.resting.items()
                       if key != exclude and r.order.symbol == order.symbol and r.order.reduce_only)
        return (position > 0 and order.side == "Sell" or position < 0 and order.side == "Buy") and order.quantity <= abs(position) - reserved

    def place(self, order: Order, now: int) -> tuple[OrderUpdate | Fill, ...]:
        if self.rate_limiter and not self.rate_limiter.allow("order", now):
            update = self._failure(order, now, "Too many visits", code=10006)
            if order.order_id not in self.orders:
                self.orders[order.order_id] = update
            return (update,)
        if order.order_id in self.orders:
            return (self._failure(order, now, "duplicate order ID"),)
        validation = self.validator.validate(order)
        if not validation.accepted:
            update = self._failure(order, now, validation.ret_msg, code=validation.ret_code)
            self.orders[order.order_id] = update
            return (update,)
        if order.symbol in self.account.instruments and not self._reduce_check(order):
            update = self._failure(order, now, "reduce-only exceeds available position")
            self.orders[order.order_id] = update
            return (update,)
        result = self.submit(order, now, charge_rate=False)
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
            self.resting[order.order_id] = self._rest(order, result.remaining)
        return (ack, *result.fills, final) if final != ack else (ack,)

    def cancel(self, order_id: str, now: int, *, reason: str = "cancel", internal: bool = False) -> tuple[OrderUpdate, ...]:
        old = self.orders.get(order_id)
        if not internal and self.rate_limiter and not self.rate_limiter.allow("order", now):
            return ((self._failure(old.order, now, "Too many visits", "cancel", 10006) if old else
                     CommandReject(order_id, "cancel", now, "Too many visits", ret_code=10006)),)
        if old is None:
            return (CommandReject(order_id, "cancel", now, "unknown order"),)
        if order_id not in self.resting:
            return (self._failure(old.order, now, "order is terminal", "cancel"),)
        del self.resting[order_id]
        update = replace(old, status="Cancelled", time_ns=now, action="cancel", reason=reason)
        self.orders[order_id] = update
        return (update,)

    def amend(self, order_id: str, now: int, *, quantity: int | None = None,
              price: int | None = None) -> tuple[OrderUpdate | Fill, ...]:
        old = self.orders.get(order_id)
        if self.rate_limiter and not self.rate_limiter.allow("order", now):
            return ((self._failure(old.order, now, "Too many visits", "amend", 10006) if old else
                     CommandReject(order_id, "amend", now, "Too many visits", ret_code=10006)),)
        if old is None:
            return (CommandReject(order_id, "amend", now, "unknown order"),)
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
            reason = self.risk_reason(residual, exclude=order_id)
            if reason:
                raise ValueError(reason)
        except ValueError as exc:
            return (self._failure(old.order, now, str(exc), "amend"),)
        result = self._execute(residual, book)
        if result.rejected:
            return (self._failure(old.order, now, result.reason, "amend"),)
        del self.resting[order_id]
        filled = old.filled + sum(f.quantity for f in result.fills)
        update = OrderUpdate(replacement, "Filled" if not result.remaining else
                             "PartiallyFilled" if filled else "New", filled, result.remaining, now, "amend")
        self.orders[order_id] = update
        if result.remaining:
            self.resting[order_id] = self._rest(replacement, result.remaining)
        return (*result.fills, update)

    def close(self, now: int, reason: str = "end of data") -> tuple[OrderUpdate, ...]:
        return tuple(update for key in tuple(self.resting)
                     for update in self.cancel(key, now, reason=reason, internal=True))

    def risk_reason(self, order: Order, *, exclude: str | None = None) -> str | None:
        return self.risk.check(order, self.resting, exclude=exclude) if self.risk else None

    def _rest(self, order: Order, remaining: int) -> RestingOrder:
        book = self.books[order.symbol]
        levels = book.bids if order.side == "Buy" else book.asks
        factor = getattr(self.fill_model, "queue_pessimism", Fraction(1))
        return RestingOrder(order, remaining, levels.get(order.price, 0) * factor)

    def _priority(self, symbol: str) -> list[RestingOrder]:
        # Stable sorting preserves arrival order among equal prices.
        return sorted((r for r in self.resting.values() if r.order.symbol == symbol),
                      key=lambda r: (r.order.side, -r.order.price if r.order.side == "Buy" else r.order.price))

    def _maker_fill(self, resting: RestingOrder, fills: tuple[Fill, ...], now: int) -> tuple:
        if not fills:
            return ()
        old = self.orders[resting.order.order_id]
        quantity = sum(f.quantity for f in fills)
        position = self.account.snapshot(old.order.symbol).position
        if old.order.reduce_only:
            allowed = abs(position) if (position > 0 and old.order.side == "Sell" or
                                       position < 0 and old.order.side == "Buy") else 0
            if quantity > allowed:
                resting.remaining += quantity
                return self.cancel(old.order_id, now, reason="reduce-only exposure changed", internal=True)
        reason = self.risk_reason(replace(old.order, quantity=quantity))
        if not reason:
            try:
                self.account.apply_fills(fills)
            except ValueError as exc:
                reason = str(exc)
        if reason:
            resting.remaining += quantity
            return self.cancel(old.order_id, now, reason=reason, internal=True)
        update = replace(old, filled=old.filled + quantity, remaining=resting.remaining,
                         status="PartiallyFilled" if resting.remaining else "Filled", time_ns=now)
        self.orders[old.order_id] = update
        if not resting.remaining:
            del self.resting[old.order_id]
        return (*fills, update)

    def on_trade(self, trade: Trade, now: int) -> tuple:
        book = self.books.get(trade.symbol)
        if book is None or not book.valid:
            return ()
        side = "Buy" if trade.side == "Sell" else "Sell"
        key = (trade.symbol, side, trade.price)
        self._traded[key] = self._traded.get(key, 0) + trade.quantity
        budget = trade.quantity
        external_ahead = 0
        updates = []
        for resting in self._priority(trade.symbol):
            if resting.order.side != side:
                continue
            if budget == 0:
                break
            if self.fill_model.name == "queue":
                if resting.order.price != trade.price:
                    continue
                # A later arrival cannot jump an earlier order when the
                # displayed size falls between their placement times.
                external_ahead = max(external_ahead, resting.queue_ahead)
                resting.queue_ahead = external_ahead
            # Later orders share the external queue, but lots already filled
            # by an earlier order cannot advance the later order's queue.
            fills = self.fill_model.on_trade(resting, trade.side, trade.price, budget)
            if fills:
                feedback = self._maker_fill(resting, fills, now)
                budget -= sum(f.quantity for f in feedback if isinstance(f, Fill))
                updates.extend(feedback)
                if self.risk and self.risk.liquidated():
                    break
        return tuple(updates)

    def on_book(self, update: BookUpdate, old_bids: dict, old_asks: dict, now: int) -> tuple:
        book = self.books[update.symbol]
        if not book.valid:
            self.invalidate(update.symbol)
            return ()
        for resting in self._priority(update.symbol):
            if update.is_snapshot:
                resting.queue_ahead = self._rest(resting.order, resting.remaining).queue_ahead
            elif self.fill_model.name == "queue":
                old = old_bids if resting.order.side == "Buy" else old_asks
                touched = dict(update.bids if resting.order.side == "Buy" else update.asks)
                price = resting.order.price
                if price not in touched:
                    continue
                traded = self._traded.get((update.symbol, resting.order.side, price), 0)
                cancellation = max(0, old.get(price, 0) - touched[price] - traded)
                if self.cancellation_rule == "ahead_of_us":
                    reduction = cancellation
                elif self.cancellation_rule == "proportional" and old.get(price, 0):
                    reduction = int(cancellation * min(Fraction(1), resting.queue_ahead / old[price]))
                else:
                    reduction = 0
                resting.queue_ahead = max(Fraction(0), resting.queue_ahead - reduction)
        if update.is_snapshot:
            self.invalidate(update.symbol)
        else:
            for price, _ in (*update.bids, *update.asks):
                for side in ("Buy", "Sell"):
                    self._traded.pop((update.symbol, side, price), None)
        updates = []
        for resting in self._priority(update.symbol):
            fills = self.fill_model.on_book(resting, book.best_bid, book.best_ask)
            updates.extend(self._maker_fill(resting, fills, now))
            if self.risk and self.risk.liquidated():
                break
        return tuple(updates)

    def invalidate(self, symbol: str) -> None:
        self._traded = {key: value for key, value in self._traded.items() if key[0] != symbol}
