"""Exact mark selection and explicit funding schedules; no wall-clock dependencies."""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable, Mapping
from types import MappingProxyType

from ..data.models import Ticker
from ..data.parser import checked_integer, exact_decimal
from .accounting import LinearAccount


@dataclass(frozen=True, slots=True)
class MarkPolicy:
    max_age_ns: int = 60_000_000_000
    fallback_to_mid: bool = True

    def __post_init__(self):
        checked_integer(self.max_age_ns, label="mark max age")


@dataclass(frozen=True, slots=True)
class FundingConfig:
    mode: str = "ignore"
    constant_rate: str | None = None
    times_ns: Mapping[str, tuple[int, ...]] = field(default_factory=dict)

    def __post_init__(self):
        if self.mode not in ("ignore", "constant", "ticker"):
            raise ValueError("unknown funding mode")
        if self.mode == "constant" and (self.constant_rate is None or not self.times_ns):
            raise ValueError("constant funding requires explicit rate and per-symbol times")
        if self.constant_rate is not None:
            exact_decimal(self.constant_rate)
        object.__setattr__(self, "times_ns", MappingProxyType({symbol: tuple(times) for symbol, times in self.times_ns.items()}))
        for times in self.times_ns.values():
            if tuple(sorted(set(times))) != tuple(times):
                raise ValueError("funding times must be unique and increasing")
            for time in times:
                checked_integer(time, label="funding time")


@dataclass(slots=True)
class _TickerState:
    mark: Fraction | None = None
    mark_time: int = 0
    rate: Fraction | None = None
    rate_time: int = 0
    next_time: int | None = None


class MarketValuation:
    def __init__(self, account: LinearAccount, books: dict, policy: MarkPolicy,
                 funding: FundingConfig, schedule: Callable, horizon: int):
        if any(symbol not in account.instruments for symbol in funding.times_ns):
            raise ValueError("unknown funding symbol")
        self.account, self.books, self.policy, self.funding = account, books, policy, funding
        self.schedule, self.horizon = schedule, horizon
        self.tickers: dict[str, _TickerState] = {}
        self.book_times = {}
        self.pending = set()
        self.paid = set()
        self.warnings: list[str] = []
        self.payments: list[tuple[int, str, Fraction]] = []
        if funding.mode == "ignore":
            self.warn("FUNDING IGNORED: results exclude funding cash flows")
        if funding.mode == "constant":
            self.warn("CONSTANT FUNDING: configured rate and schedule replace recorded funding")
            for symbol, times in funding.times_ns.items():
                for time in times:
                    self._funding_at(symbol, time)

    def warn(self, message: str):
        if message not in self.warnings:
            self.warnings.append(message)

    def _expiry(self, time: int):
        expiry = time + self.policy.max_age_ns + 1
        if expiry <= self.horizon:
            self.schedule(expiry, "valuation", None)

    def _funding_at(self, symbol: str, time: int):
        key = (symbol, time)
        if time <= self.horizon and key not in self.pending and key not in self.paid:
            self.pending.add(key)
            self.schedule(time, "funding", key)

    def book(self, symbol: str, now: int):
        self.book_times[symbol] = now
        self._expiry(now)
        self.refresh(now)

    def ticker(self, update: Ticker, now: int):
        if update.is_snapshot:
            old = self.tickers.pop(update.symbol, None)
            if old and old.next_time is not None and old.next_time > now:
                self.pending.discard((update.symbol, old.next_time))
        state = self.tickers.setdefault(update.symbol, _TickerState())
        if update.mark_price is not None:
            state.mark, state.mark_time = update.mark_price, now
            self._expiry(now)
        if update.funding_rate is not None:
            state.rate, state.rate_time = update.funding_rate, now
        if self.funding.mode == "ticker" and update.next_funding_ns is not None:
            if state.next_time is not None and state.next_time != update.next_funding_ns and state.next_time > now:
                self.pending.discard((update.symbol, state.next_time))
            state.next_time = update.next_funding_ns
        if self.funding.mode == "ticker" and state.next_time is not None:
            if state.next_time >= now:
                self._funding_at(update.symbol, state.next_time)
            else:
                self.warn(f"{update.symbol}: past ticker funding time ignored")
        self.refresh(now)

    def disconnect(self, now: int):
        self.tickers.clear()
        self.book_times.clear()
        if self.funding.mode == "ticker":
            self.pending.clear()
        self.refresh(now)

    def fresh(self, time: int, now: int):
        return 0 <= now - time <= self.policy.max_age_ns

    def refresh(self, now: int):
        for symbol in self.account.instruments:
            state = self.tickers.get(symbol)
            mark = state.mark if state and state.mark is not None and self.fresh(state.mark_time, now) else None
            book = self.books.get(symbol)
            if (mark is None and self.policy.fallback_to_mid and book and book.valid and
                    symbol in self.book_times and self.fresh(self.book_times[symbol], now)):
                mark = Fraction(book.best_bid + book.best_ask, 2)
            self.account.mark(mark, symbol=symbol)
            if mark is None and self.account.snapshot(symbol).position:
                self.warn(f"{symbol}: open position has no fresh mark; equity unavailable")

    def pay(self, key: tuple[str, int], now: int):
        if key not in self.pending or key in self.paid:
            return
        self.pending.remove(key)
        self.paid.add(key)
        symbol, _ = key
        if self.funding.mode == "ticker":
            state = self.tickers.get(symbol)
            if (not state or state.rate is None or state.mark is None or
                    not self.fresh(state.rate_time, now) or not self.fresh(state.mark_time, now)):
                self.warn(f"{symbol}: funding skipped; missing/stale ticker rate or mark")
                return
            rate, mark = state.rate, state.mark
        else:
            rate = exact_decimal(self.funding.constant_rate)
            mark = self.account.snapshot(symbol).mark_price
            if mark is None:
                self.warn(f"{symbol}: funding skipped; no fresh mark")
                return
        amount = self.account.apply_funding(rate, mark, symbol=symbol)
        self.payments.append((now, symbol, amount))
