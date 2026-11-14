from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from ..core import EventQueue, Fill, LinearAccount, Order, OrderExchange, OrderValidator, RateLimiter
from ..core.latency import LatencySampler, LatencySpec, OrderedLatencyChannel
from ..data.books import LocalBook
from ..data.reader import checked_replay
from ..data.parser import Instrument, checked_integer
from ..data.models import BookUpdate, NormalizedEvent, Trade, Ticker
from ..core.risk import MarginConfig, MarginRisk
from ..core.valuation import FundingConfig, MarkPolicy, MarketValuation
from .strategy import BookView, Gateway, Strategy, StrategyContext


@dataclass(frozen=True, slots=True)
class RunResult:
    fills: tuple
    account: object
    delivered_events: tuple[tuple[int, str], ...]
    order_updates: tuple = ()
    status: str = "COMPLETED"
    warnings: tuple[str, ...] = ()
    funding_payments: tuple = ()
    fill_model: str = "trade_through"
    funding_mode: str = "ignore"


@dataclass(slots=True)
class _Gateway(Gateway):
    runner: BacktestRunner

    def send_order(self, order: Order) -> None:
        self.runner.submit(order)

    def cancel_order(self, order_id: str) -> None:
        self.runner.command("cancel", order_id)

    def amend_order(self, order_id: str, *, quantity: int | None = None, price: int | None = None) -> None:
        self.runner.command("amend", (order_id, quantity, price))

    def set_timer(self, timer_id: str, time_ns: int) -> None:
        self.runner.set_timer(timer_id, time_ns)

    def now(self) -> int:
        return self.runner.now_ns


class BacktestRunner:
    """Single-use deterministic scheduler; all executions use the validated core."""

    def __init__(
        self, strategy_factory: Callable[[], Strategy], *,
        market_data_latency: LatencySpec = LatencySpec(),
        order_latency: LatencySpec = LatencySpec(),
        ack_latency: LatencySpec = LatencySpec(), seed: int = 0,
        account: LinearAccount | None = None,
        instruments: dict[str, Instrument] | None = None,
        rate_limiter: RateLimiter | None = None,
        end_time_ns: int | None = None, max_events: int = 1_000_000,
        fill_model: str = "trade_through", queue_pessimism=1,
        cancellation_rule: str = "behind_us",
        mark_policy: MarkPolicy = MarkPolicy(), funding: FundingConfig = FundingConfig(),
        margin: MarginConfig | None = None,
    ) -> None:
        self.strategy = strategy_factory()
        if account is None and instruments is None:
            raise ValueError("runner requires account or instrument metadata")
        if account is not None and instruments is not None and dict(account.instruments) != instruments:
            raise ValueError("runner/account instrument metadata disagree")
        self.account = account if account is not None else LinearAccount(instruments=instruments)
        self.exchange_books: dict[str, LocalBook] = {}
        self.exchange = OrderExchange(self.exchange_books, OrderValidator(dict(self.account.instruments)),
                                      self.account, rate_limiter=rate_limiter, fill_model=fill_model,
                                      queue_pessimism=queue_pessimism, cancellation_rule=cancellation_rule)
        self.mark_policy, self.funding_config = mark_policy, funding
        self.risk = MarginRisk(self.account, self.exchange_books, margin) if margin else None
        self.exchange.risk = self.risk
        self.matcher = self.exchange.matcher
        self.strategy_books: dict[str, BookView] = {}
        self.events = EventQueue()
        self.md_channel = OrderedLatencyChannel(LatencySampler(market_data_latency, seed))
        self.order_channel = OrderedLatencyChannel(LatencySampler(order_latency, seed + 1))
        self.ack_channel = OrderedLatencyChannel(LatencySampler(ack_latency, seed + 2))
        self.now_ns = 0
        self.end_time_ns = end_time_ns
        self.max_events = checked_integer(max_events, minimum=1, label="max_events")
        self._fills, self._updates, self._delivered = [], [], []
        self._used = self._closing = False
        self.status = "COMPLETED"

    def submit(self, order: Order) -> None:
        self.command("order", order)

    def command(self, kind: str, payload: object) -> None:
        if self._closing:
            raise RuntimeError("run is closing; commands are disabled")
        self.events.push(self.order_channel.arrival(self.now_ns), kind, payload)

    def set_timer(self, timer_id: str, time_ns: int) -> None:
        checked_integer(time_ns, label="timer time")
        if self._closing or time_ns < self.now_ns:
            raise ValueError("timer is in the past or run is closing")
        if self.end_time_ns is None or time_ns <= self.end_time_ns:
            self.events.push(time_ns, "timer", timer_id)

    def run(self, events: Iterable[NormalizedEvent]) -> RunResult:
        if self._used:
            raise RuntimeError("runner is single-use")
        self._used = True
        inputs = tuple(checked_replay(events))
        if self.end_time_ns is None:
            self.end_time_ns = inputs[-1].time_ns if inputs else 0
        checked_integer(self.end_time_ns, label="end time")
        for event in inputs:
            if event.time_ns <= self.end_time_ns:
                self.events.push(event.time_ns, "market", event)
        self.valuation = MarketValuation(self.account, self.exchange_books, self.mark_policy,
                                         self.funding_config, self.events.push, self.end_time_ns)
        context = StrategyContext(_Gateway(self))
        self.strategy.on_start(context)
        processed = 0
        while True:
            if not self.events:
                if self._closing:
                    break
                self._closing = True
                self._feedback(self.exchange.close(self.now_ns))
                continue
            event = self.events.pop()
            if self.status == "LIQUIDATED" and event.kind != "feedback":
                continue
            self.now_ns = event.time_ns
            if self.status != "LIQUIDATED":
                self.valuation.refresh(self.now_ns)
            processed += 1
            if processed > self.max_events:
                raise RuntimeError("simulation event budget exceeded (possible zero-time loop)")
            if event.kind == "market":
                self._market_event(event.payload)
            elif event.kind == "deliver":
                self._deliver(event.payload)
            elif event.kind == "feedback":
                self._delivered.append((self.now_ns, type(event.payload).__name__))
                if isinstance(event.payload, Fill):
                    self.strategy.on_fill(event.payload)
                else:
                    self.strategy.on_order_update(event.payload)
            elif event.kind == "order":
                self._feedback(self.exchange.place(event.payload, self.now_ns))
            elif event.kind == "cancel":
                self._feedback(self.exchange.cancel(event.payload, self.now_ns))
            elif event.kind == "amend":
                order_id, quantity, price = event.payload
                self._feedback(self.exchange.amend(order_id, self.now_ns, quantity=quantity, price=price))
            elif event.kind == "timer":
                self.strategy.on_timer(event.payload)
            elif event.kind == "funding":
                self.valuation.pay(event.payload, self.now_ns)
            elif event.kind == "valuation":
                pass
            if self.risk and self.status != "LIQUIDATED" and self.risk.liquidated():
                self.status = "LIQUIDATED"
                self._closing = True
                self._feedback(self.exchange.close(self.now_ns, "liquidated"))
        if self.status != "LIQUIDATED":
            self.valuation.refresh(self.now_ns)
        if self.funding_config.mode == "ticker" and not self.valuation.payments:
            self.valuation.warn("TICKER FUNDING: no payments observed; verify ticker/schedule coverage")
        self.strategy.on_end(context)
        return RunResult(tuple(self._fills), self.account.snapshot(), tuple(self._delivered),
                         tuple(self._updates), self.status, tuple(self.valuation.warnings),
                         tuple(self.valuation.payments), self.exchange.fill_model.name,
                         self.funding_config.mode)

    def _feedback(self, updates: tuple) -> None:
        for update in updates:
            if isinstance(update, Fill):
                self._fills.append(update)
            else:
                self._updates.append(update)
            self.events.push(self.ack_channel.arrival(self.now_ns), "feedback", update)

    def _market_event(self, event: NormalizedEvent) -> None:
        if event.kind in ("connected", "disconnected"):
            for book in self.exchange_books.values():
                book.invalidate(event.kind + " marker")
                self.matcher.reset_shadow(book.symbol)
                self.exchange.invalidate(book.symbol)
                self.events.push(self.md_channel.arrival(event.time_ns), "deliver", BookView.from_book(book))
            self.valuation.disconnect(self.now_ns)
            return
        if event.kind == "ticker":
            self.valuation.ticker(event.payload, self.now_ns)
            return
        if event.kind == "book":
            update = event.payload
            assert isinstance(update, BookUpdate)
            book = self.exchange_books.setdefault(update.symbol, LocalBook(update.symbol))
            was_valid = book.valid
            old_bids, old_asks = dict(book.bids), dict(book.asks)
            applied = book.apply(update)
            if update.is_snapshot or not book.valid:
                self.matcher.reset_shadow(update.symbol)
            elif applied:
                self.matcher.reset_levels(update.symbol, update.bids, update.asks)
            if applied or was_valid != book.valid:
                self.valuation.book(update.symbol, self.now_ns)
                if self.risk and self.risk.liquidated():
                    return
                self._feedback(self.exchange.on_book(update, old_bids, old_asks, self.now_ns))
                self.events.push(self.md_channel.arrival(event.time_ns), "deliver", BookView.from_book(book))
            return
        if event.kind == "trade" and isinstance(event.payload, Trade):
            self._feedback(self.exchange.on_trade(event.payload, self.now_ns))
            self.events.push(self.md_channel.arrival(event.time_ns), "deliver", event.payload)

    def _deliver(self, payload: object) -> None:
        self._delivered.append((self.now_ns, type(payload).__name__))
        if isinstance(payload, BookView):
            self.strategy_books[payload.symbol] = payload
            self.strategy.on_book(payload.symbol, payload)
        elif isinstance(payload, Trade):
            self.strategy.on_trade(payload)
