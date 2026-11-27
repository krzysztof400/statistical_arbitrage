from fractions import Fraction
import gzip
import json

import pytest

from backtester import Instrument, parse_record
from backtester.core import (Fill, FundingConfig, LatencySpec, LinearAccount, MarginConfig,
                             MarkPolicy, Order, RateLimiter, TokenBucket)
from backtester.data.models import NormalizedEvent, Ticker, Trade
from backtester.data.reader import iter_events
from backtester.research import BacktestRunner
from test_lifecycle import INST, Strategy, exchange, market


def trade(time, quantity, *, price=99, side="Sell", symbol="X"):
    return NormalizedEvent(time, time, "trade", time, Trade(symbol, time, side, price, quantity, str(time)))


def ticker(time, *, mark=None, rate=None, next_time=None, snapshot=False, symbol="X"):
    return NormalizedEvent(time, time, "ticker", time,
                           Ticker(symbol, time, snapshot, mark, rate, next_time), "ts")


class Maker(Strategy):
    def on_book(self, symbol, book):
        if not self.updates:
            self.ctx.gateway.send_order(Order("maker", symbol, "Buy", 5, "PostOnly", 99))


def test_queue_depletes_and_fills_excess_of_same_print_with_delayed_feedback():
    runner = BacktestRunner(Maker, instruments=INST, fill_model="queue", ack_latency=LatencySpec(value_ns=1))
    result = runner.run([market(), trade(20, 12), trade(30, 2), trade(40, 1)])
    assert [f.quantity for f in result.fills] == [2, 2, 1]
    assert [(u.status, u.remaining) for u in result.order_updates] == [
        ("New", 5), ("PartiallyFilled", 3), ("PartiallyFilled", 1), ("Filled", 0)]
    assert [time for time, _ in runner.strategy.fills] == [21, 31, 41]
    assert result.account.position == 5
    assert all(f.liquidity == "maker" for f in result.fills)


@pytest.mark.parametrize("rule,expected", [("behind_us", 0), ("ahead_of_us", 3), ("proportional", 1)])
def test_queue_cancellation_rules_and_trade_explanation(rule, expected):
    result = BacktestRunner(Maker, instruments=INST, fill_model="queue", cancellation_rule=rule).run([
        market(), trade(20, 4), market(30, uid=2, bids=((99, 2),), asks=()), trade(40, 5),
    ])
    # Queue 10 -> trade leaves 6; drop 10->2 includes 4 traded + 4 cancelled.
    assert sum(f.quantity for f in result.fills) == expected


def test_queue_wrong_aggressor_does_not_deplete_and_pessimism_is_exact():
    result = BacktestRunner(Maker, instruments=INST, fill_model="queue", queue_pessimism="0.25").run([
        market(), trade(20, 100, side="Buy"), trade(30, 3), trade(40, 2),
    ])
    assert [f.quantity for f in result.fills] == [2]
    # Fractional external queue 2.5 leaves .5 lots of eligible volume in first print:
    # individual fills require integer lots; conservative sub-lot residue is discarded.


@pytest.mark.parametrize("model", ["queue", "trade_through"])
def test_trade_volume_is_allocated_once_by_price_then_arrival(model):
    class Several(Strategy):
        def on_book(self, symbol, book):
            for key, price in (("low", 98), ("first", 99), ("second", 99)):
                self.ctx.gateway.send_order(Order(key, symbol, "Buy", 3, "Limit", price))

    price = 99 if model == "queue" else 97
    result = BacktestRunner(Several, instruments=INST, fill_model=model, queue_pessimism=0).run([
        market(), trade(20, 4, price=price),
    ])
    assert [(f.order_id, f.quantity) for f in result.fills] == [("first", 3), ("second", 1)]


def test_queue_new_order_has_fresh_visible_ahead_and_amend_loses_priority():
    ex = exchange()
    ex.fill_model = __import__("backtester.core", fromlist=["create_fill_model"]).create_fill_model("queue", queue_pessimism=0)
    for key in ("one", "two"):
        ex.place(Order(key, "X", "Buy", 3, "Limit", 99), 10)
    ex.amend("one", 11, quantity=4)
    feedback = ex.on_trade(trade(20, 4).payload, 20)
    assert [(f.order_id, f.quantity) for f in feedback if isinstance(f, Fill)] == [("two", 3), ("one", 1)]


@pytest.mark.parametrize("model", ["optimistic", "trade_through", "queue"])
def test_invalid_books_block_all_maker_models_and_snapshot_recovers(model):
    disconnected = NormalizedEvent(20, 20, "disconnected", 1)
    result = BacktestRunner(Maker, instruments=INST, fill_model=model, queue_pessimism=0).run([
        market(), disconnected, trade(30, 100, price=98),
        market(40, bids=((97, 10),), asks=((99, 10),)), trade(50, 5, price=99 if model == "queue" else 98),
    ])
    assert sum(f.quantity for f in result.fills) == 5
    assert next(u.time_ns for u in result.order_updates if u.status == "Filled") >= 40


def test_trade_through_is_strict_and_optimistic_fills_at_limit():
    events = [market(), trade(20, 10), market(30, uid=2, bids=((99, 0), (97, 10)), asks=((101, 0), (99, 10))), trade(40, 2, price=98)]
    optimistic = BacktestRunner(Maker, instruments=INST, fill_model="optimistic").run(events)
    conservative = BacktestRunner(Maker, instruments=INST, fill_model="trade_through").run(events)
    assert [(f.price, f.quantity) for f in optimistic.fills] == [(99, 5)]
    assert [(f.price, f.quantity) for f in conservative.fills] == [(99, 2)]
    assert conservative.fill_model == "trade_through"


def test_shadow_consumption_side_and_deletion_reset():
    ex = exchange()
    ex.place(Order("buy", "X", "Buy", 10, "Market"), 10)
    ex.place(Order("sell", "X", "Sell", 10, "Market"), 10)
    ex.matcher.reset_levels("X", ((99, 0),), ())
    assert ex.place(Order("buy2", "X", "Buy", 1, "Market"), 11)[-1].filled == 0
    assert ex.place(Order("sell2", "X", "Sell", 1, "Market"), 11)[-1].filled == 1


def test_ticker_schema_v2_raw_gzip_reader_and_v1_compatibility(tmp_path):
    raw = {"topic": "tickers.X", "type": "snapshot", "ts": 10, "cs": 4,
           "data": {"symbol": "X", "markPrice": "100.25", "fundingRate": "0.000123456789", "nextFundingTime": "20"}}
    encoded = json.dumps(raw)
    assert parse_record(999, encoded, INST) == ()
    parsed = parse_record(999, encoded, INST, schema_version=2)[0]
    assert (parsed.time_ns, parsed.time_source) == (10_000_000, "ts")
    assert parsed.payload.mark_price == Fraction(401, 4)
    assert parsed.payload.funding_rate == Fraction("0.000123456789")
    assert parsed.payload.next_funding_ns == 20_000_000
    path = tmp_path / "ticker.gz"
    with gzip.open(path, "wt") as output:
        output.write("999\t" + encoded + "\n999\t" + encoded + "\n")
    assert len(list(iter_events(path, INST, initial_session="s0", schema_version=2))) == 1
    assert list(iter_events(path, INST, initial_session="s0")) == []


@pytest.mark.parametrize("field,value", [("markPrice", "NaN"), ("markPrice", "0"),
                                        ("fundingRate", 0.1), ("nextFundingTime", "-1"), ("nextFundingTime", None)])
def test_malformed_ticker_fields_fail(field, value):
    raw = {"topic": "tickers.X", "type": "delta", "ts": 10, "cs": 1, "data": {"symbol": "X", field: value}}
    with pytest.raises(ValueError):
        parse_record(99, json.dumps(raw), INST, schema_version=2)


def test_mark_preference_staleness_boundary_fallback_and_expiry_without_new_input():
    class Observer(Strategy):
        def on_start(self, ctx):
            super().on_start(ctx)
            for time in (20, 21, 25, 26):
                ctx.gateway.set_timer(str(time), time)

        def on_timer(self, timer_id):
            observations.append((self.ctx.gateway.now(), runner.account.snapshot("X").mark_price))

    observations = []
    runner = BacktestRunner(Observer, instruments=INST, mark_policy=MarkPolicy(max_age_ns=10), end_time_ns=26)
    result = runner.run([market(), ticker(10, mark=Fraction(401, 4)), market(15, uid=2, asks=((101, 12),), bids=())])
    assert observations == [(20, Fraction(401, 4)), (21, Fraction(100)), (25, Fraction(100)), (26, None)]
    assert result.account.positions["X"].mark_price is None


def test_ticker_delta_carries_fields_snapshot_and_disconnect_clear_state():
    runner = BacktestRunner(Strategy, instruments=INST, funding=FundingConfig(mode="ticker"), end_time_ns=30)
    result = runner.run([ticker(10, mark=Fraction(100), rate=Fraction("0.001"), next_time=20, snapshot=True),
                         ticker(15, rate=Fraction("0.002")),
                         ticker(21, snapshot=True), NormalizedEvent(25, 25, "disconnected", 1)])
    assert result.funding_payments == ((20, "X", Fraction(0)),)
    assert result.account.positions["X"].mark_price is None
    assert not runner.valuation.tickers


def test_ticker_funding_uses_latest_exact_rate_and_mark_once_at_boundary():
    class Buyer(Strategy):
        def on_book(self, symbol, book):
            if not self.updates:
                self.ctx.gateway.send_order(Order("buy", symbol, "Buy", 2, "Market"))

    result = BacktestRunner(Buyer, instruments=INST, funding=FundingConfig(mode="ticker")).run([
        market(), ticker(11, mark=Fraction(100), rate=Fraction("0.001"), next_time=20, snapshot=True),
        ticker(20, rate=Fraction("0.000123456789"), next_time=30), ticker(25, next_time=30), ticker(30, next_time=40),
    ])
    expected = -200 * Fraction("0.000123456789")
    assert result.funding_payments == ((20, "X", expected), (30, "X", expected))
    assert result.account.funding == expected * 2


def test_funding_stale_sources_skip_with_warning_and_rescheduled_times_are_fenced():
    runner = BacktestRunner(Strategy, instruments=INST, funding=FundingConfig(mode="ticker"),
                            mark_policy=MarkPolicy(max_age_ns=5), end_time_ns=40)
    result = runner.run([ticker(10, mark=Fraction(100), rate=Fraction("0.01"), next_time=20),
                         ticker(11, next_time=30)])
    assert result.funding_payments == ()
    assert any("funding skipped" in w for w in result.warnings)
    assert ("X", 20) not in runner.valuation.paid
    assert ("X", 30) in runner.valuation.paid


def test_constant_funding_requires_explicit_inputs_and_has_exact_direction():
    with pytest.raises(ValueError):
        FundingConfig(mode="constant")
    account = LinearAccount("1000", instruments=INST)
    account.apply_fill(Fill("short", "X", "Sell", 100, 2))
    result = BacktestRunner(Strategy, account=account,
                            funding=FundingConfig(mode="constant", constant_rate="0.01", times_ns={"X": (20,)}),
                            end_time_ns=20).run([market()])
    assert result.funding_payments == ((20, "X", Fraction(2)),)
    assert any("CONSTANT FUNDING" in w for w in result.warnings)


def test_margin_boundary_reserves_resting_exposure_and_failed_amend_is_atomic():
    class Trader(Strategy):
        def on_book(self, symbol, book):
            g = self.ctx.gateway
            g.send_order(Order("one", "X", "Buy", 1, "Limit", 99))
            g.amend_order("one", quantity=3)
            g.send_order(Order("two", "X", "Buy", 2, "Limit", 99))

    result = BacktestRunner(Trader, account=LinearAccount("100", instruments=INST),
                            margin=MarginConfig("1", "0.05")).run([market()])
    updates = result.order_updates
    assert [(u.action, u.accepted) for u in updates[:3]] == [("create", True), ("amend", False), ("create", False)]
    assert updates[-1].order.quantity == 1


@pytest.mark.parametrize("cash,expected", [("101.5", "Filled"), ("101.49", "Rejected")])
def test_taker_margin_includes_spread_loss(cash, expected):
    class Buyer(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("o", "X", "Buy", 1, "Market"))

    result = BacktestRunner(Buyer, account=LinearAccount(cash, instruments=INST),
                            margin=MarginConfig("1", "0.01")).run([market(bids=((100, 10),))])
    assert next(u for u in result.order_updates if u.order_id == "o" and u.status != "New").status == expected


def test_missing_marks_block_risk_but_reduce_only_can_close_and_rechecks_resting_exposure():
    account = LinearAccount("1000", instruments=INST)
    account.apply_fill(Fill("entry", "X", "Buy", 100, 2))

    class Trader(Strategy):
        def on_book(self, symbol, book):
            g = self.ctx.gateway
            g.send_order(Order("open", "X", "Buy", 1, "Market"))
            g.send_order(Order("reduce", "X", "Sell", 2, "Limit", 102, reduce_only=True))
            g.send_order(Order("close", "X", "Sell", 2, "Market"))

    result = BacktestRunner(Trader, account=account, margin=MarginConfig("1", "0.01"),
                            mark_policy=MarkPolicy(fallback_to_mid=False), fill_model="trade_through").run([
        market(), trade(20, 3, price=103, side="Buy"),
    ])
    assert result.order_updates[0].status == "Rejected"
    assert result.account.position == 0
    assert sum(f.quantity for f in result.fills) == 2
    assert any(u.reason == "reduce-only exposure changed" for u in result.order_updates)


@pytest.mark.parametrize("mark,status", [(10, "COMPLETED"), (9, "LIQUIDATED")])
def test_liquidation_strict_boundary_stops_future_execution(mark, status):
    account = LinearAccount("91", instruments=INST)
    account.apply_fill(Fill("entry", "X", "Buy", 100, 1))
    result = BacktestRunner(Strategy, account=account, margin=MarginConfig("1", "0.1"),
                            mark_policy=MarkPolicy(fallback_to_mid=False)).run([
        ticker(10, mark=Fraction(mark)), ticker(20, mark=Fraction(200)),
    ])
    # At mark 10 equity=1 maintenance=1; at mark 9 equity=0 maintenance=.9.
    assert result.status == status
    assert result.account.equity == (Fraction(191) if status == "COMPLETED" else Fraction(0))


def test_seeded_model_runs_are_identical_and_rate_limit_failures_delayed():
    def run():
        return BacktestRunner(Maker, instruments=INST, fill_model="queue", queue_pessimism=0,
                              market_data_latency=LatencySpec(distribution="uniform", low_ns=0, high_ns=2),
                              ack_latency=LatencySpec(distribution="uniform", low_ns=2, high_ns=4), seed=42).run([
            market(), trade(20, 2), trade(30, 3),
        ])
    assert run() == run()

    class Trader(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("one", symbol, "Buy", 1, "Limit", 99))
            self.ctx.gateway.send_order(Order("two", symbol, "Buy", 1, "Market"))

    runner = BacktestRunner(Trader, instruments=INST, rate_limiter=RateLimiter({"order": TokenBucket(1, 0)}),
                            ack_latency=LatencySpec(value_ns=3))
    result = runner.run([market()])
    assert any(u.ret_code == 10006 for u in result.order_updates)
    assert all(time >= 13 for time, _ in runner.strategy.updates)


@pytest.mark.parametrize("model", ["optimistic", "trade_through", "queue"])
def test_sell_maker_models_scaled_fees_and_pnl(model):
    inst = {"X": Instrument.from_strings("X", "0.5", "0.01")}
    account = LinearAccount("100", instruments=inst, maker_bps="-1")

    class Seller(Strategy):
        def on_book(self, symbol, book):
            if not self.updates:
                self.ctx.gateway.send_order(Order("s", symbol, "Sell", 2, "PostOnly", 101))

    events = [market()]
    if model == "optimistic":
        events.append(market(20, uid=2, bids=((99, 0), (101, 10)), asks=((101, 0), (103, 10))))
    else:
        events.append(trade(20, 2, side="Buy", price=101 if model == "queue" else 102))
    result = BacktestRunner(Seller, account=account, fill_model=model, queue_pessimism=0).run(events)
    assert [(f.side, f.price, f.quantity) for f in result.fills] == [("Sell", 101, 2)]
    assert result.account.positions["X"].basis == Fraction("1.01")
    assert result.account.fees == Fraction("-0.000101")


def test_funding_causes_liquidation_cancels_resting_and_freezes_breach_valuation():
    account = LinearAccount("20", instruments=INST)
    account.apply_fill(Fill("entry", "X", "Buy", 100, 1))

    class Rest(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("rest", symbol, "Sell", 1, "Limit", 200, reduce_only=True))

    result = BacktestRunner(Rest, account=account, margin=MarginConfig("10", "0.1"),
                            ack_latency=LatencySpec(value_ns=100), mark_policy=MarkPolicy(max_age_ns=50),
                            funding=FundingConfig("constant", "0.11", {"X": (20,)}), end_time_ns=30).run([market()])
    assert result.status == "LIQUIDATED"
    assert result.account.equity == 9
    assert result.account.positions["X"].mark_price == 100
    assert result.order_updates[-1].reason == "liquidated"
    assert result.order_updates[-1].time_ns == 20


def test_margin_checks_worst_recorded_market_depth_and_reserves_fees():
    class Buyer(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("o", symbol, "Buy", 2, "Market"))

    result = BacktestRunner(Buyer, account=LinearAccount("203", instruments=INST),
                            margin=MarginConfig("1", "0.01")).run([
        market(asks=((101, 1), (200, 1))),
    ])
    assert result.fills == ()
    assert result.order_updates[0].reason == "insufficient initial margin"


def test_all_failed_commands_consume_rate_tokens_and_duplicate_preserves_original_order():
    ex = exchange()
    ex.rate_limiter = RateLimiter({"order": TokenBucket(1, 0)})
    assert ex.cancel("unknown", 1)[0].reason == "unknown order"
    assert ex.amend("unknown", 2)[0].ret_code == 10006
    assert ex.place(Order("o", "X", "Buy", 1, "Market"), 3)[0].ret_code == 10006

    ex = exchange()
    original = Order("o", "X", "Buy", 2, "Limit", 99)
    ex.place(original, 1)
    duplicate = ex.place(Order("o", "X", "Sell", 5, "Limit", 101), 2)[0]
    assert duplicate.order == original
    assert duplicate.remaining == 2


def test_margin_across_symbols_with_nonunit_scales_and_mark_expiry_warning():
    instruments = {"X": INST["X"], "Y": Instrument.from_strings("Y", "0.5", "0.01")}
    account = LinearAccount("100", instruments=instruments)
    account.apply_fill(Fill("y", "Y", "Buy", 200, 100))  # 100 USDT gross
    class Buyer(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("o", "X", "Buy", 1, "Market"))

    result = BacktestRunner(Buyer, account=account, margin=MarginConfig("1", "0.01"),
                            mark_policy=MarkPolicy(max_age_ns=10), end_time_ns=30).run([
        ticker(5, mark=Fraction(200), symbol="Y"), market(),
    ])
    assert result.order_updates[0].reason == "insufficient initial margin"
    assert result.account.equity is None
    assert any("Y: open position has no fresh mark" in warning for warning in result.warnings)


def test_maker_margin_rechecks_after_account_loses_funds():
    other = {"X": INST["X"], "Y": Instrument.from_strings("Y", "1", "1")}
    account = LinearAccount("100", instruments=other)
    account.apply_fill(Fill("entry", "Y", "Buy", 100, 1))
    runner = BacktestRunner(Maker, account=account, fill_model="queue", queue_pessimism=0,
                            margin=MarginConfig("10", "0.01"))
    result = runner.run([ticker(5, mark=Fraction(100), symbol="Y"), market(),
                         ticker(15, mark=Fraction(50), symbol="Y"), trade(20, 5)])
    assert result.fills == ()
    assert result.order_updates[-1].reason == "insufficient initial margin"


def test_mark_breach_prevents_optimistic_fill_at_same_book_update():
    account = LinearAccount("100", instruments=INST)
    account.apply_fill(Fill("entry", "X", "Buy", 100, 10))

    class Buyer(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("b", symbol, "Buy", 1, "PostOnly", 99))

    result = BacktestRunner(Buyer, account=account, fill_model="optimistic",
                            margin=MarginConfig("20", "0.05")).run([
        market(), market(20, uid=2, bids=((99, 0), (1, 1)), asks=((101, 0), (99, 1))),
    ])
    assert result.fills == ()
    assert result.status == "LIQUIDATED"
    assert result.order_updates[-1].reason == "liquidated"
    assert result.order_updates[-1].time_ns == 20


def test_ticker_mode_warns_when_no_funding_schedule_is_recorded():
    result = BacktestRunner(Strategy, instruments=INST, funding=FundingConfig("ticker")).run([market()])
    assert any("no payments observed" in warning for warning in result.warnings)


def test_raw_mixed_topic_v2_replay_drives_validated_fill_and_exact_funding(tmp_path):
    messages = [
        {"topic": "orderbook.50.X", "type": "snapshot", "cts": 10,
         "data": {"s": "X", "u": 1, "seq": 1, "b": [["99", "10"]], "a": [["101", "10"]]}},
        {"topic": "tickers.X", "type": "snapshot", "ts": 11, "cs": 1,
         "data": {"symbol": "X", "markPrice": "100", "fundingRate": "0.001", "nextFundingTime": "20"}},
        {"topic": "publicTrade.X", "data": [{"s": "X", "T": 30, "S": "Buy", "p": "101", "v": "1", "i": "t"}]},
    ]
    path = tmp_path / "recorded.gz"
    with gzip.open(path, "wt") as output:
        for message in messages:
            output.write("999\t" + json.dumps(message) + "\n")

    class Buyer(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("entry", symbol, "Buy", 2, "Market"))

    result = BacktestRunner(Buyer, account=LinearAccount("1000", instruments=INST),
                            funding=FundingConfig("ticker"), margin=MarginConfig("5", "0.01")).run(
        iter_events(path, INST, initial_session="clipped", schema_version=2))
    assert result.account.position == 2
    assert [(fill.price, fill.quantity) for fill in result.fills] == [(101, 2)]
    assert result.funding_payments == ((20_000_000, "X", Fraction("-0.2")),)
    assert result.account.equity == Fraction("997.8")


def test_two_resting_orders_share_only_volume_left_after_external_queue():
    class TwoOrders(Strategy):
        def on_book(self, symbol, book):
            for order_id in ("first", "second"):
                self.ctx.gateway.send_order(Order(order_id, symbol, "Buy", 3, "PostOnly", 99))

    runner = BacktestRunner(TwoOrders, instruments=INST, fill_model="queue")
    result = runner.run([market(), trade(20, 12), trade(30, 2)])
    # Ten visible lots are ahead of both orders. Two lots reach us in each print.
    assert [(row["time_ns"], row["order_id"], row["quantity"]) for row in result.report.fills] == [
        (20, "first", 2), (30, "first", 1), (30, "second", 1),
    ]


@pytest.mark.parametrize("snapshot", [False, True])
def test_constant_funding_survives_ticker_rescheduling(snapshot):
    account = LinearAccount("1000", instruments=INST)
    account.apply_fill(Fill("entry", "X", "Buy", 100, 2))
    funding = FundingConfig(mode="constant", constant_rate="0.01", times_ns={"X": (30,)})
    result = BacktestRunner(Strategy, account=account, funding=funding, end_time_ns=40).run([
        ticker(10, mark=100, next_time=30),
        ticker(20, mark=100, rate=Fraction("0.5"), next_time=40, snapshot=snapshot),
    ])
    assert result.funding_payments == ((30, "X", -2),)


def test_queue_keeps_arrival_priority_when_visible_depth_drops():
    class TwoOrders(Strategy):
        def on_book(self, symbol, book):
            order_id = "first" if self.ctx.gateway.now() == 10 else "second"
            self.ctx.gateway.send_order(Order(order_id, symbol, "Buy", 2, "PostOnly", 99))

    result = BacktestRunner(TwoOrders, instruments=INST, fill_model="queue").run([
        market(), market(20, uid=2, bids=((99, 4),), asks=()),
        trade(30, 8), trade(40, 5),
    ])
    assert [(row["time_ns"], row["order_id"], row["quantity"]) for row in result.report.fills] == [
        (40, "first", 2), (40, "second", 1),
    ]


def test_maker_overflow_cancels_order_without_booking_a_fill():
    ex = exchange()
    ex.account.apply_fill(Fill("seed", "X", "Buy", 100, 2**63 - 1))
    before = ex.account.snapshot()
    ex.place(Order("maker", "X", "Buy", 1, "PostOnly", 99), 10)
    cancelled, = ex.on_trade(trade(20, 1, price=98).payload, 20)
    assert (cancelled.status, cancelled.filled, cancelled.remaining) == ("Cancelled", 0, 1)
    assert cancelled.reason == "position overflow"
    assert ex.account.snapshot() == before
