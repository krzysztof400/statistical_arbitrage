from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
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
from .reports import ReportData
from ..data.quality import data_quality
from ..data.serialization import value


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
    report: ReportData | None = None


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
        strategy_parameters: dict | None = None,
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
        self.resolved_config = value({
            "strategy": f"{type(self.strategy).__module__}.{type(self.strategy).__qualname__}",
            "strategy_parameters": strategy_parameters or {}, "seed": seed,
            "instruments": self.account.instruments, "initial_account": self.account.snapshot(),
            "maker_bps": self.account.maker_bps, "taker_bps": self.account.taker_bps,
            "latency": {"market_data": market_data_latency, "order": order_latency, "ack": ack_latency},
            "empirical_samples": {"market_data": self.md_channel.sampler._samples,
                                  "order": self.order_channel.sampler._samples,
                                  "ack": self.ack_channel.sampler._samples},
            "rate_limits": rate_limiter.buckets if rate_limiter else None,
            "max_events": self.max_events, "fill_model": fill_model,
            "queue_pessimism": str(queue_pessimism), "cancellation_rule": cancellation_rule,
            "mark_policy": mark_policy, "funding": funding, "margin": margin,
            "shadow_consumption": self.matcher.shadow_consumption,
        })
        # Empirical contents, rather than host paths, identify the actual model.
        for spec in self.resolved_config["latency"].values():
            spec.pop("empirical_path")
        self._report_orders, self._report_fills, self._equity, self._mids = [], [], [], []
        self._command_decisions, self._decisions, self._order_symbols = {}, {}, {}
        self._liquidation_time = None
        self._record_equity()

    def submit(self, order: Order) -> None:
        self.command("order", order)

    def command(self, kind: str, payload: object) -> None:
        if self._closing:
            raise RuntimeError("run is closing; commands are disabled")
        event = self.events.push(self.order_channel.arrival(self.now_ns), kind, payload)
        if kind in ("order", "amend"):
            if kind == "order":
                self._order_symbols.setdefault(payload.order_id, payload.symbol)
            symbol = payload.symbol if kind == "order" else self._order_symbols.get(payload[0])
            book = self.strategy_books.get(symbol)
            mid = Fraction(book.best_bid + book.best_ask, 2) if book and book.valid else None
            self._command_decisions[event.sequence] = (self.now_ns, mid)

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
        self.market_cutoff_ns = 0
        for event in inputs:
            if event.time_ns <= self.end_time_ns:
                self.events.push(event.time_ns, "market", event)
                self.market_cutoff_ns = event.time_ns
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
            elif event.kind in ("deliver", "feedback", "timer", "strategy_work"):
                self._strategy_event(event.kind, event.payload)
            elif event.kind == "order":
                updates = self.exchange.place(event.payload, self.now_ns)
                decision = self._command_decisions.pop(event.sequence)
                if updates[0].accepted:
                    self._decisions[event.payload.order_id] = decision
                self._feedback(updates)
            elif event.kind == "cancel":
                self._feedback(self.exchange.cancel(event.payload, self.now_ns))
            elif event.kind == "amend":
                order_id, quantity, price = event.payload
                updates = self.exchange.amend(order_id, self.now_ns, quantity=quantity, price=price)
                decision = self._command_decisions.pop(event.sequence)
                if any(getattr(update, "accepted", False) for update in updates):
                    self._decisions[order_id] = decision
                self._feedback(updates)
            elif event.kind == "funding":
                self.valuation.pay(event.payload, self.now_ns)
            elif event.kind == "valuation":
                pass
            if self.risk and self.status != "LIQUIDATED" and self.risk.liquidated():
                self.status = "LIQUIDATED"
                self._liquidation_time = self.now_ns
                self._closing = True
                self._feedback(self.exchange.close(self.now_ns, "liquidated"))
            self._record_equity()
        if self.status != "LIQUIDATED":
            self.valuation.refresh(self.now_ns)
        if self.funding_config.mode == "ticker" and not self.valuation.payments:
            self.valuation.warn("TICKER FUNDING: no payments observed; verify ticker/schedule coverage")
        self.strategy.on_end(context)
        self._record_equity()
        self.resolved_config["end_time_ns"] = self.end_time_ns
        self.resolved_config["report_end_ns"] = max(self.now_ns, self.end_time_ns)
        quality = data_quality(inputs, self.account.instruments,
                               end_time_ns=self._liquidation_time if self._liquidation_time is not None else self.end_time_ns)
        report = ReportData(self.resolved_config, tuple(self._report_orders), tuple(self._report_fills),
                            tuple(self._equity), tuple(self._mids), quality, self.account.snapshot(),
                            self.status, tuple(self.valuation.warnings), tuple(self.valuation.payments))
        return RunResult(tuple(self._fills), self.account.snapshot(), tuple(self._delivered),
                         tuple(self._updates), self.status, tuple(self.valuation.warnings),
                         tuple(self.valuation.payments), self.exchange.fill_model.name,
                         self.funding_config.mode, report)

    def _strategy_event(self, kind, payload):
        if kind == "deliver":
            self._deliver(payload)
        elif kind == "timer":
            self.strategy.on_timer(payload)
        elif kind == "feedback":
            self._delivered.append((self.now_ns, type(payload).__name__))
            if isinstance(payload, Fill):
                self.strategy.on_fill(payload)
            else:
                self.strategy.on_order_update(payload)
        else:
            raise RuntimeError(f"unknown strategy event: {kind}")

    def _record_equity(self):
        snapshot = self.account.snapshot()
        row = {"time_ns": self.now_ns, **{name: getattr(snapshot, name) for name in
               ("cash", "equity", "realized_pnl", "unrealized_pnl", "fees", "funding")}}
        if self._equity and self._equity[-1]["time_ns"] == self.now_ns:
            self._equity[-1] = row
        else:
            self._equity.append(row)

    def _feedback(self, updates: tuple) -> None:
        for update in updates:
            if isinstance(update, Fill):
                self._fills.append(update)
                decision_time, mid = self._decisions.get(update.order_id, (None, None))
                book = self.exchange_books[update.symbol]
                self._report_fills.append({**value(update), "time_ns": self.now_ns,
                                           "execution_mid": Fraction(book.best_bid + book.best_ask, 2),
                                           "decision_time_ns": decision_time, "decision_mid": mid})
            else:
                self._updates.append(update)
                order = getattr(update, "order", None)
                row = {"time_ns": self.now_ns, "order_id": update.order_id,
                       "symbol": order.symbol if order else None,
                       "side": order.side if order else None, "quantity": order.quantity if order else None,
                       "price": order.price if order else None, "order_type": order.order_type if order else None,
                       "reduce_only": order.reduce_only if order else None,
                       "status": getattr(update, "status", "CommandRejected"),
                       "action": update.action, "accepted": update.accepted,
                       "filled": getattr(update, "filled", None), "remaining": getattr(update, "remaining", None),
                       "reason": update.reason, "ret_code": update.ret_code}
                self._report_orders.append(row)
            self.events.push(self.ack_channel.arrival(self.now_ns), "feedback", update)

    def _market_event(self, event: NormalizedEvent) -> None:
        if event.kind in ("connected", "disconnected"):
            for book in self.exchange_books.values():
                book.invalidate(event.kind + " marker")
                self.matcher.reset_shadow(book.symbol)
                self.exchange.invalidate(book.symbol)
                self._mids.append({"time_ns": self.now_ns, "symbol": book.symbol, "mid": None})
                self._schedule_book(event.time_ns, book, None)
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
            self._mids.append({"time_ns": self.now_ns, "symbol": book.symbol,
                               "mid": Fraction(book.best_bid + book.best_ask, 2) if book.valid else None})
            if update.is_snapshot or not book.valid:
                self.matcher.reset_shadow(update.symbol)
            elif applied:
                self.matcher.reset_levels(update.symbol, update.bids, update.asks)
            if applied or was_valid != book.valid:
                self.valuation.book(update.symbol, self.now_ns)
                if self.risk and self.risk.liquidated():
                    return
                self._feedback(self.exchange.on_book(update, old_bids, old_asks, self.now_ns))
                self._schedule_book(event.time_ns, book, update)
            return
        if event.kind == "trade" and isinstance(event.payload, Trade):
            self._feedback(self.exchange.on_trade(event.payload, self.now_ns))
            self._schedule_trade(event.time_ns, event.payload)

    def _schedule_trade(self, time_ns: int, trade: Trade) -> None:
        self.events.push(self.md_channel.arrival(time_ns), "deliver", trade)

    def _schedule_book(self, time_ns: int, book: LocalBook, update: BookUpdate | None) -> None:
        self.events.push(self.md_channel.arrival(time_ns), "deliver", BookView.from_book(book))

    def _deliver(self, payload: object) -> None:
        self._delivered.append((self.now_ns, type(payload).__name__))
        if isinstance(payload, BookView):
            self.strategy_books[payload.symbol] = payload
            self.strategy.on_book(payload.symbol, payload)
        elif isinstance(payload, Trade):
            self.strategy.on_trade(payload)
