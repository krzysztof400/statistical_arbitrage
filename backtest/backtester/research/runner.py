from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from ..core import EventQueue, LinearAccount, Order, TakerMatcher
from ..core.latency import LatencySampler, LatencySpec, OrderedLatencyChannel
from ..data.books import LocalBook
from ..data.reader import checked_replay
from ..data.parser import Instrument
from ..data.models import BookUpdate, NormalizedEvent, Trade
from .strategy import BookView, Gateway, Strategy, StrategyContext


@dataclass(frozen=True, slots=True)
class RunResult:
    fills: tuple
    account: object
    delivered_events: tuple[tuple[int, str], ...]


@dataclass(slots=True)
class _Gateway(Gateway):
    runner: BacktestRunner

    def send_order(self, order: Order) -> None:
        self.runner.submit(order)

    def now(self) -> int:
        return self.runner.now_ns


class BacktestRunner:
    """Small deterministic in-process runner for the research strategy API."""

    def __init__(
        self,
        strategy_factory: Callable[[], Strategy],
        *,
        market_data_latency: LatencySpec = LatencySpec(),
        order_latency: LatencySpec = LatencySpec(),
        seed: int = 0,
        account: LinearAccount | None = None,
        instruments: dict[str, Instrument] | None = None,
    ) -> None:
        self.strategy = strategy_factory()
        if account is None and instruments is None:
            raise ValueError("runner requires account or instrument metadata")
        if account is not None and instruments is not None and dict(account.instruments) != instruments:
            raise ValueError("runner/account instrument metadata disagree")
        self.account = account if account is not None else LinearAccount(instruments=instruments)
        self.matcher = TakerMatcher()
        self.exchange_books: dict[str, LocalBook] = {}
        self.strategy_books: dict[str, BookView] = {}
        self.events = EventQueue()
        self.md_channel = OrderedLatencyChannel(LatencySampler(market_data_latency, seed))
        self.order_channel = OrderedLatencyChannel(LatencySampler(order_latency, seed + 1))
        self.now_ns = 0
        self._fills = []
        self._delivered: list[tuple[int, str]] = []

    def submit(self, order: Order) -> None:
        arrival = self.order_channel.arrival(self.now_ns)
        self.events.push(arrival, "order", order)

    def run(self, events: Iterable[NormalizedEvent]) -> RunResult:
        for event in checked_replay(events):
            self.events.push(event.time_ns, "market", event)
        context = StrategyContext(_Gateway(self))
        self.strategy.on_start(context)
        while self.events:
            event = self.events.pop()
            self.now_ns = event.time_ns
            if event.kind == "market":
                self._market_event(event.payload, context)
            elif event.kind == "deliver":
                self._deliver(event.payload, context)
            elif event.kind == "order":
                self._execute_order(event.payload, context)
        self.strategy.on_end(context)
        return RunResult(tuple(self._fills), self.account.snapshot(), tuple(self._delivered))

    def _market_event(self, event: NormalizedEvent, context: StrategyContext) -> None:
        if event.kind in ("connected", "disconnected"):
            for book in self.exchange_books.values():
                book.invalidate(event.kind + " marker")
                self.matcher.reset_shadow(book.symbol)
                self.events.push(self.md_channel.arrival(event.time_ns), "deliver", BookView.from_book(book))
            return
        if event.kind == "book":
            update = event.payload
            assert isinstance(update, BookUpdate)
            book = self.exchange_books.setdefault(update.symbol, LocalBook(update.symbol))
            was_valid = book.valid
            applied = book.apply(update)
            if update.is_snapshot:
                self.matcher.reset_shadow(update.symbol)
            if applied or was_valid != book.valid:
                delivery = self.md_channel.arrival(event.time_ns)
                self.events.push(delivery, "deliver", BookView.from_book(book))
            return
        if event.kind == "trade" and isinstance(event.payload, Trade):
            delivery = self.md_channel.arrival(event.time_ns)
            self.events.push(delivery, "deliver", event.payload)

    def _deliver(self, payload: object, context: StrategyContext) -> None:
        self._delivered.append((self.now_ns, type(payload).__name__))
        if isinstance(payload, BookView):
            self.strategy_books[payload.symbol] = payload
            self.strategy.on_book(payload.symbol, payload)
        elif isinstance(payload, Trade):
            self.strategy.on_trade(payload)

    def _execute_order(self, order: Order, context: StrategyContext) -> None:
        book = self.exchange_books.get(order.symbol)
        if book is None:
            return
        self.strategy.on_order_update(order)
        result = self.matcher.execute(order, book)
        for fill in result.fills:
            self._fills.append(fill)
            self.account.apply_fill(fill)
            self.strategy.on_fill(fill)
