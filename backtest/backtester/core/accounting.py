from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import Mapping

from ..data.parser import INT64_MAX, Instrument, checked_integer, exact_decimal
from .matching import Fill


def format_usdt(value: Fraction | Decimal | str | int) -> str:
    """Report eight decimals, half even, without using Decimal context precision."""
    exact = value if isinstance(value, Fraction) else exact_decimal(value)
    magnitude = abs(exact) * 100_000_000
    rounded, remainder = divmod(magnitude.numerator, magnitude.denominator)
    if remainder * 2 > magnitude.denominator or (remainder * 2 == magnitude.denominator and rounded % 2):
        rounded += 1
    whole, fractional = divmod(rounded, 100_000_000)
    return f"{'-' if exact < 0 else ''}{whole}.{fractional:08d}"


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    symbol: str
    position: int
    basis: Fraction
    average_entry: Fraction | None
    mark_price: Fraction | None
    realized_pnl: Fraction
    unrealized_pnl: Fraction | None
    fees: Fraction
    funding: Fraction


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    positions: Mapping[str, AccountSnapshot]
    initial_cash: Fraction
    cash: Fraction
    realized_pnl: Fraction
    unrealized_pnl: Fraction | None
    fees: Fraction
    funding: Fraction
    equity: Fraction | None

    @property
    def position(self) -> int:
        return self._single().position

    @property
    def average_entry(self) -> Fraction | None:
        return self._single().average_entry

    def _single(self) -> AccountSnapshot:
        if len(self.positions) != 1:
            raise ValueError("select a symbol in a multi-symbol portfolio")
        return next(iter(self.positions.values()))


@dataclass(slots=True)
class _Position:
    lots: int = 0
    basis: Fraction = Fraction(0)
    realized: Fraction = Fraction(0)
    fees: Fraction = Fraction(0)
    funding: Fraction = Fraction(0)
    mark: Fraction | None = None


class LinearAccount:
    """Exact one-way USDT portfolio, with independent tick/lot scales per symbol."""

    def __init__(self, wallet_balance: Decimal | str = "0", *,
                 instruments: Mapping[str, Instrument], maker_bps: Decimal | str = "0",
                 taker_bps: Decimal | str = "0") -> None:
        if not instruments or any(key != inst.symbol for key, inst in instruments.items()):
            raise ValueError("explicit symbol-keyed instrument metadata is required")
        self.instruments = MappingProxyType(dict(instruments))
        self.initial_cash = exact_decimal(wallet_balance)
        self.maker_bps, self.taker_bps = exact_decimal(maker_bps), exact_decimal(taker_bps)
        self._positions = {symbol: _Position() for symbol in instruments}

    def _symbol(self, symbol: str | None) -> str:
        if symbol is None:
            if len(self.instruments) != 1:
                raise ValueError("symbol is required for a multi-symbol portfolio")
            symbol = next(iter(self.instruments))
        if symbol not in self.instruments:
            raise ValueError(f"unknown instrument {symbol}")
        return symbol

    @property
    def positions(self) -> Mapping[str, AccountSnapshot]:
        return MappingProxyType({symbol: self.snapshot(symbol) for symbol in self.instruments})

    @property
    def position(self) -> int:
        return self._positions[self._symbol(None)].lots

    @property
    def average_entry(self) -> Fraction | None:
        return self.snapshot(self._symbol(None)).average_entry

    @property
    def fees(self) -> Fraction:
        return sum((p.fees for p in self._positions.values()), Fraction(0))

    def notional(self, symbol: str, price: int, quantity: int) -> Fraction:
        symbol = self._symbol(symbol)
        checked_integer(price, minimum=1, label="fill price")
        checked_integer(quantity, minimum=1, label="fill quantity")
        return price * quantity * self.instruments[symbol].scale

    def apply_fill(self, fill: Fill) -> None:
        self._apply_fill(fill, self._positions[self._symbol(fill.symbol)])

    def apply_fills(self, fills: tuple[Fill, ...]) -> None:
        """Book all executions of a match atomically."""
        if len(fills) == 1:
            self.apply_fill(fills[0])
            return
        staged = {}
        for fill in fills:
            if fill.symbol not in staged:
                staged[fill.symbol] = replace(self._positions[self._symbol(fill.symbol)])
            self._apply_fill(fill, staged[fill.symbol])
        self._positions.update(staged)

    def _apply_fill(self, fill: Fill, state: _Position) -> None:
        notional = self.notional(fill.symbol, fill.price, fill.quantity)
        if fill.side not in ("Buy", "Sell") or fill.liquidity not in ("maker", "taker"):
            raise ValueError("invalid fill side/liquidity")
        signed = fill.quantity if fill.side == "Buy" else -fill.quantity
        new_position = state.lots + signed
        if not -2**63 <= new_position <= INT64_MAX:
            raise ValueError("position overflow")
        fee_bps = self.maker_bps if fill.liquidity == "maker" else self.taker_bps
        if state.lots == 0 or (state.lots > 0) == (signed > 0):
            state.basis += notional
        else:
            closing = min(abs(state.lots), fill.quantity)
            released = state.basis * closing / abs(state.lots)
            close_notional = fill.price * closing * self.instruments[fill.symbol].scale
            state.realized += (1 if state.lots > 0 else -1) * (close_notional - released)
            state.basis -= released
            opening = fill.quantity - closing
            if opening:
                state.basis = fill.price * opening * self.instruments[fill.symbol].scale
        state.lots = new_position
        if not state.lots:
            state.basis = Fraction(0)
        state.fees += notional * fee_bps / 10000

    def apply_funding(self, rate: Decimal | str | Fraction, mark_price: Fraction | int, *, symbol: str | None = None) -> Fraction:
        symbol = self._symbol(symbol)
        mark = self._mark_value(mark_price)
        rate_value = rate if isinstance(rate, Fraction) else exact_decimal(rate)
        state = self._positions[symbol]
        payment = -state.lots * mark * self.instruments[symbol].scale * rate_value
        state.funding += payment
        return payment

    @staticmethod
    def _mark_value(price: Fraction | int) -> Fraction:
        if not isinstance(price, (int, Fraction)) or isinstance(price, bool) or not 0 < price <= INT64_MAX:
            raise ValueError("mark must be positive rational ticks within int64 range")
        return Fraction(price)

    def mark(self, price: Fraction | int | None, *, symbol: str | None = None) -> None:
        symbol = self._symbol(symbol)
        mark = None if price is None else self._mark_value(price)
        self._positions[symbol].mark = mark

    def snapshot(self, symbol: str | None = None) -> AccountSnapshot | PortfolioSnapshot:
        if symbol is not None:
            symbol = self._symbol(symbol)
            p, scale = self._positions[symbol], self.instruments[symbol].scale
            average = p.basis / (abs(p.lots) * scale) if p.lots else None
            unrealized = (Fraction(0) if not p.lots else None if p.mark is None else
                          (1 if p.lots > 0 else -1) * (abs(p.lots) * p.mark * scale - p.basis))
            return AccountSnapshot(symbol, p.lots, p.basis, average, p.mark, p.realized, unrealized, p.fees, p.funding)
        positions = self.positions
        realized = sum((p.realized_pnl for p in positions.values()), Fraction(0))
        fees = sum((p.fees for p in positions.values()), Fraction(0))
        funding = sum((p.funding for p in positions.values()), Fraction(0))
        unrealized = (None if any(p.unrealized_pnl is None for p in positions.values()) else
                      sum((p.unrealized_pnl for p in positions.values()), Fraction(0)))
        cash = self.initial_cash + realized - fees + funding
        equity = None if unrealized is None else cash + unrealized
        return PortfolioSnapshot(positions, self.initial_cash, cash, realized, unrealized, fees, funding, equity)
