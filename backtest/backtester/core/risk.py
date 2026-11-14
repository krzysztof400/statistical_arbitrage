"""Configured simplified portfolio margin, deliberately independent of venue tiers."""
from dataclasses import dataclass
from fractions import Fraction

from ..data.parser import exact_decimal
from .matching import Order


@dataclass(frozen=True, slots=True)
class MarginConfig:
    leverage: str
    maintenance_rate: str

    def __post_init__(self):
        if exact_decimal(self.leverage) <= 0 or not 0 <= exact_decimal(self.maintenance_rate) < 1:
            raise ValueError("invalid leverage or maintenance rate")


class MarginRisk:
    def __init__(self, account, books, config: MarginConfig):
        self.account, self.books, self.config = account, books, config

    def _notional(self, symbol, price, quantity):
        return price * quantity * self.account.instruments[symbol].scale

    def gross(self):
        snapshot = self.account.snapshot()
        if snapshot.equity is None:
            return None
        return sum((self._notional(s, p.mark_price, abs(p.position))
                    for s, p in snapshot.positions.items() if p.position), Fraction(0))

    def check(self, order: Order, resting: dict, *, exclude=None):
        position = self.account.snapshot(order.symbol)
        closing = ((position.position > 0 and order.side == "Sell" or
                    position.position < 0 and order.side == "Buy") and order.quantity <= abs(position.position))
        if closing:
            return None
        snapshot = self.account.snapshot()
        gross = self.gross()
        if gross is None or snapshot.equity is None or position.mark_price is None:
            return "margin unavailable: missing fresh mark"
        reserved = Fraction(0)
        for key, r in resting.items():
            if key == exclude or r.order.reduce_only:
                continue
            mark = snapshot.positions[r.order.symbol].mark_price
            if mark is None:
                return "margin unavailable: resting exposure has no fresh mark"
            value = self._notional(r.order.symbol, max(mark, r.order.price), r.remaining)
            reserved += value / exact_decimal(self.config.leverage)
            reserved += value * max(Fraction(0), self.account.maker_bps, self.account.taker_bps) / 10000
        book = self.books[order.symbol]
        # Market orders have no slippage cap: reserve at the worst recorded
        # opposite level, including shadow-depleted top levels conservatively.
        reference = order.price if order.price is not None else (
            max(book.asks) if order.side == "Buy" else min(book.bids))
        signed = order.quantity if order.side == "Buy" else -order.quantity
        increase = max(0, abs(position.position + signed) - abs(position.position))
        notional = self._notional(order.symbol, max(reference, position.mark_price), increase)
        fees = self._notional(order.symbol, reference, order.quantity) * max(Fraction(0), self.account.maker_bps, self.account.taker_bps) / 10000
        slippage = self._notional(order.symbol, max(Fraction(0),
                     reference - position.mark_price if order.side == "Buy" else position.mark_price - reference), order.quantity)
        required = (gross + notional) / exact_decimal(self.config.leverage) + reserved + fees + slippage
        return "insufficient initial margin" if required > snapshot.equity else None

    def liquidated(self):
        gross = self.gross()
        equity = self.account.snapshot().equity
        return gross is not None and equity is not None and equity < gross * exact_decimal(self.config.maintenance_rate)
