from __future__ import annotations

import json
import gzip
from decimal import Decimal

from backtester import Instrument, LocalBook, parse_record
from backtester.core import EventQueue, LatencySpec, LinearAccount, Order, OrderValidator, TakerExchange, TakerMatcher, create_fill_model
from backtester.data.reader import iter_merged_events
from backtester.research import BacktestRunner


def message(topic: str, payload: dict, *, kind: str = "snapshot", cts: int = 100) -> str:
    return json.dumps({"topic": topic, "type": kind, "cts": cts, "data": payload})


def instrument() -> Instrument:
    return Instrument.from_strings("BTCUSDT", "0.5", "0.001")


def book_event(update_id: int = 1, *, cts: int = 100):
    return parse_record(
        1,
        message(
            "orderbook.50.BTCUSDT",
            {"s": "BTCUSDT", "u": update_id, "seq": update_id, "b": [["100.0", "2.000"]], "a": [["100.5", "3.000"]]},
            kind="snapshot" if update_id == 1 else "delta",
            cts=cts,
        ),
        {"BTCUSDT": instrument()},
    )[0]


def test_parser_normalizes_book_and_trade_batch() -> None:
    book = book_event().payload
    assert (book.bids, book.asks) == (((200, 2000),), ((201, 3000),))
    trade_events = parse_record(
        2,
        json.dumps({"topic": "publicTrade.BTCUSDT", "cts": 101, "data": [{"s": "BTCUSDT", "T": 101, "S": "Buy", "p": "100.5", "v": "0.001", "i": "x"}]}),
        {"BTCUSDT": instrument()},
    )
    assert trade_events[0].payload.price == 201
    assert trade_events[0].payload.quantity == 1


def test_local_book_requires_snapshot_after_gap_and_recovers() -> None:
    book = LocalBook("BTCUSDT", continuity="strict_consecutive")
    assert book.apply(book_event().payload)
    assert not book.apply(book_event(3).payload)
    assert not book.valid
    assert not book.apply(book_event(4).payload)
    assert book.apply(book_event(1, cts=200).payload)
    assert book.valid
    assert len(book.gaps) == 1


def test_taker_walks_ask_and_accounting_uses_instrument_scales() -> None:
    book = LocalBook("BTCUSDT")
    assert book.apply(book_event().payload)
    result = TakerMatcher().execute(Order("o1", "BTCUSDT", "Buy", 2500, "Market"), book)
    assert [(fill.price, fill.quantity) for fill in result.fills] == [(201, 2500)]
    account = LinearAccount("1000", instruments={"BTCUSDT": instrument()}, taker_bps="10")
    account.apply_fill(result.fills[0])
    account.mark(202)
    snapshot = account.snapshot()
    assert snapshot.position == 2500
    assert snapshot.realized_pnl == Decimal("0")
    assert snapshot.fees == Decimal("0.25125")


def test_event_queue_is_stable_for_equal_timestamps() -> None:
    queue = EventQueue()
    queue.push(1, "first")
    queue.push(1, "second")
    assert queue.pop().kind == "first"
    assert queue.pop().kind == "second"


def test_runner_delivers_book_before_strategy_order_arrival() -> None:
    class BuyOnce:
        def __init__(self) -> None:
            self.ctx = None
            self.fills = []

        def on_start(self, ctx) -> None:
            self.ctx = ctx

        def on_book(self, symbol, book) -> None:
            if book.best_ask is not None:
                self.ctx.gateway.send_order(Order("o1", symbol, "Buy", 1, "Market"))

        def on_trade(self, trade) -> None:
            pass

        def on_order_update(self, order) -> None:
            pass

        def on_fill(self, fill) -> None:
            self.fills.append(fill)

        def on_end(self, ctx) -> None:
            pass

    strategy = BuyOnce()
    result = BacktestRunner(lambda: strategy, instruments={"BTCUSDT": instrument()}).run([book_event()])
    assert len(result.fills) == 1
    assert result.fills[0].price == 201


def test_runner_does_not_leak_newer_exchange_book_state() -> None:
    seen: list[int | None] = []

    class Observer:
        def on_start(self, ctx) -> None:
            pass

        def on_book(self, symbol, book) -> None:
            seen.append(book.best_ask)

        def on_trade(self, trade) -> None:
            pass

        def on_order_update(self, order) -> None:
            pass

        def on_fill(self, fill) -> None:
            pass

        def on_end(self, ctx) -> None:
            pass

    later = parse_record(
        1,
        message("orderbook.50.BTCUSDT", {"s": "BTCUSDT", "u": 2, "seq": 2, "b": [], "a": [["100.5", "0"], ["101.0", "3.000"]]}, kind="delta", cts=101),
        {"BTCUSDT": instrument()},
    )[0]
    BacktestRunner(lambda: Observer(), instruments={"BTCUSDT": instrument()}, market_data_latency=LatencySpec(value_ns=10)).run([book_event(), later])
    assert seen == [201, 202]


def test_runner_invalidates_books_on_disconnect_marker() -> None:
    class Observer:
        def on_start(self, ctx) -> None:
            pass

        def on_book(self, symbol, book) -> None:
            pass

        def on_trade(self, trade) -> None:
            pass

        def on_order_update(self, order) -> None:
            pass

        def on_fill(self, fill) -> None:
            pass

        def on_end(self, ctx) -> None:
            pass

    from backtester.data.models import NormalizedEvent

    runner = BacktestRunner(lambda: Observer(), instruments={"BTCUSDT": instrument()})
    result = runner.run(
        [book_event(), NormalizedEvent(2, 101_000_000, "disconnected", 1)]
    )
    assert result.fills == ()
    assert not runner.exchange_books["BTCUSDT"].valid


def test_fill_models_have_distinct_explicit_rules() -> None:
    order = Order("maker", "BTCUSDT", "Buy", 3, "Limit", price=200)
    optimistic = create_fill_model("optimistic")
    resting = __import__("backtester.core.fillmodels", fromlist=["RestingOrder"]).RestingOrder(order, 3)
    fills = optimistic.on_book(resting, 199, 200)
    assert fills[0].quantity == 3


def test_merged_reader_deduplicates_overlapping_gzip_records(tmp_path) -> None:
    raw = "1\t" + message("orderbook.50.BTCUSDT", {"s": "BTCUSDT", "u": 1, "seq": 1, "b": [["100.0", "1.000"]], "a": [["100.5", "1.000"]]}, cts=10) + "\n"
    paths = []
    for index in range(2):
        path = tmp_path / f"part{index}.jsonl.gz"
        with gzip.open(path, "wt", encoding="utf-8") as target:
            target.write(raw)
        paths.append(path)
    events = list(iter_merged_events(paths, {"BTCUSDT": instrument()}, initial_session="s0"))
    assert len(events) == 1


def test_exchange_validates_then_accounts_accepted_order() -> None:
    book = LocalBook("BTCUSDT")
    assert book.apply(book_event().payload)
    account = LinearAccount("1000", instruments={"BTCUSDT": instrument()})
    exchange = TakerExchange({"BTCUSDT": book}, OrderValidator({"BTCUSDT": instrument()}), account)
    result = exchange.submit(Order("o1", "BTCUSDT", "Buy", 1, "Market"), 100)
    assert result.accepted
    assert account.position == 1


def test_accounting_resets_entry_on_position_reversal_and_uses_maker_fee() -> None:
    account = LinearAccount("0", instruments={"BTCUSDT": instrument()}, maker_bps="1", taker_bps="10")
    from backtester.core.matching import Fill

    account.apply_fill(Fill("sell", "BTCUSDT", "Sell", 100, 2))
    account.apply_fill(Fill("buy", "BTCUSDT", "Buy", 90, 3, "maker"))
    assert account.position == 1
    assert account.average_entry == 90
    assert account.fees == Decimal("0.0001135")
