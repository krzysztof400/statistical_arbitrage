from dataclasses import replace

import pytest

from backtester import Instrument
from backtester.core import LatencySpec, LinearAccount, Order, OrderExchange, OrderValidator
from backtester.data.books import LocalBook
from backtester.data.models import BookUpdate, NormalizedEvent
from backtester.research import BacktestRunner


INST = {"X": Instrument.from_strings("X", "1", "1")}


def market(time=10, *, uid=1, bids=((99, 10),), asks=((101, 10),)):
    return NormalizedEvent(time, time, "book", uid,
                           BookUpdate("X", uid, uid, uid == 1, bids, asks))


def exchange():
    book = LocalBook("X")
    book.apply(market().payload)
    return OrderExchange({"X": book}, OrderValidator(INST), LinearAccount("10000", instruments=INST))


class Strategy:
    def on_start(self, ctx):
        self.ctx = ctx
        self.updates, self.fills = [], []

    def on_book(self, symbol, book):
        pass

    def on_trade(self, trade):
        pass

    def on_order_update(self, update):
        self.updates.append((self.ctx.gateway.now(), update))

    def on_fill(self, fill):
        self.fills.append((self.ctx.gateway.now(), fill))

    def on_timer(self, timer_id):
        pass

    def on_end(self, ctx):
        pass


@pytest.mark.parametrize("kind,status,filled,remaining", [
    ("Market", "Cancelled", 10, 5), ("IOC", "Cancelled", 10, 5),
    ("FOK", "Rejected", 0, 15), ("Limit", "PartiallyFilled", 10, 5),
    ("PostOnly", "Rejected", 0, 15),
])
def test_order_terminal_and_residual_semantics(kind, status, filled, remaining):
    ex = exchange()
    ex.place(Order("o", "X", "Buy", 15, kind, None if kind == "Market" else 101), 10)
    update = ex.orders["o"]
    assert (update.status, update.filled, update.remaining) == (status, filled, remaining)
    assert ("o" in ex.resting) == (kind == "Limit")
    if kind == "FOK":
        assert ex.place(Order("next", "X", "Buy", 10, "Market"), 11)[-1].status == "Filled"


def test_post_only_rests_cancel_amend_and_failed_amend_preserves_order():
    ex = exchange()
    ex.place(Order("o", "X", "Buy", 15, "PostOnly", 99), 10)
    assert ex.orders["o"].status == "New"
    assert not ex.amend("o", 11, price=101)[0].accepted
    assert ex.resting["o"].order.price == 99
    assert ex.amend("o", 12, quantity=3)[-1].remaining == 3
    assert ex.cancel("o", 13)[0].status == "Cancelled"
    assert not ex.cancel("o", 14)[0].accepted
    assert not ex.place(Order("o", "X", "Buy", 1, "Market"), 15)[0].accepted
    assert not ex.cancel("missing", 16)[0].accepted
    assert not ex.amend("missing", 16, price=99)[0].accepted


def test_amend_total_includes_prior_fills_and_revalidates():
    ex = exchange()
    ex.place(Order("o", "X", "Buy", 15, "Limit", 101), 10)
    assert not ex.amend("o", 11, quantity=10)[0].accepted
    assert ex.orders["o"].remaining == 5
    update = ex.amend("o", 12, quantity=12, price=99)[-1]
    assert (update.filled, update.remaining) == (10, 2)


def test_ack_fills_rejects_and_timers_have_virtual_delays():
    class Trader(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("ok", symbol, "Buy", 1, "Market"))
            self.ctx.gateway.send_order(Order("bad", "missing", "Buy", 1, "Market"))
            self.ctx.gateway.set_timer("t", 11)

        def on_timer(self, timer_id):
            assert self.ctx.gateway.now() == 11

    trader = Trader()
    runner = BacktestRunner(lambda: trader, instruments=INST, order_latency=LatencySpec(value_ns=2),
                            ack_latency=LatencySpec(value_ns=3), end_time_ns=11)
    result = runner.run([market()])
    assert [t for t, _ in trader.updates] == [15, 15, 15]
    assert trader.fills[0][0] == 15
    assert [u.status for _, u in trader.updates] == ["New", "Filled", "Rejected"]
    assert len(result.fills) == 1
    with pytest.raises(RuntimeError, match="single-use"):
        runner.run([])


def test_end_of_data_cancels_and_timer_outside_horizon_is_ignored():
    class Trader(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("rest", symbol, "Buy", 1, "Limit", 99))
            self.ctx.gateway.set_timer("never", 100)

        def on_timer(self, timer_id):
            pytest.fail("timer beyond input horizon")

    result = BacktestRunner(Trader, instruments=INST).run([market()])
    assert [(u.status, u.time_ns) for u in result.order_updates] == [("New", 10), ("Cancelled", 10)]
    assert result.order_updates[-1].reason == "end of data"


def test_per_level_shadow_reset_preserves_untouched_liquidity():
    class Trader(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order(str(self.ctx.gateway.now()), symbol, "Buy", 10, "Market"))

    result = BacktestRunner(Trader, instruments=INST).run([
        market(10), market(20, uid=2, bids=((99, 9),), asks=()),
        market(30, uid=3, bids=(), asks=((101, 10),)),
    ])
    assert [f.quantity for f in result.fills] == [10, 10]
    assert [u.status for u in result.order_updates if u.order_id == "20"] == ["New", "Cancelled"]


def test_cancel_amend_races_follow_outbound_arrival_order():
    class Trader(Strategy):
        def on_book(self, symbol, book):
            g = self.ctx.gateway
            g.send_order(Order("o", symbol, "Buy", 1, "Limit", 99))
            g.amend_order("o", quantity=2)
            g.cancel_order("o")
            g.amend_order("o", quantity=3)

    result = BacktestRunner(Trader, instruments=INST).run([market()])
    assert [(u.action, u.accepted) for u in result.order_updates] == [
        ("create", True), ("amend", True), ("cancel", True), ("amend", False)]


def test_reduce_only_and_market_min_notional_are_validated():
    ex = exchange()
    assert not ex.place(Order("reduce", "X", "Sell", 1, "Market", reduce_only=True), 10)[0].accepted
    inst = {"X": replace(INST["X"], min_notional=200)}
    ex = OrderExchange(ex.books, OrderValidator(inst), LinearAccount("1000", instruments=inst))
    assert not ex.place(Order("small", "X", "Buy", 1, "Market"), 10)[0].accepted


def test_invalid_book_rejects_and_event_budget_bounds_feedback_loop():
    ex = exchange()
    ex.books["X"].invalidate("disconnect")
    assert not ex.place(Order("o", "X", "Buy", 1, "Market"), 10)[0].accepted

    class Loop(Strategy):
        def on_start(self, ctx):
            super().on_start(ctx)
            ctx.gateway.set_timer("loop", 0)

        def on_timer(self, timer_id):
            self.ctx.gateway.set_timer("loop", 0)

    with pytest.raises(RuntimeError, match="event budget"):
        BacktestRunner(Loop, instruments=INST, max_events=10).run([market()])


def test_failed_multilevel_fok_preserves_account_and_depth():
    from backtester.core import Fill

    ex = exchange()
    ex.books["X"].apply(market(asks=((101, 1), (102, 1))).payload)
    ex.account.apply_fill(Fill("seed", "X", "Buy", 100, 2**63 - 2))
    before = ex.account.snapshot()
    rejected, = ex.place(Order("overflow", "X", "Buy", 2, "FOK", 102), 10)
    assert not rejected.accepted and rejected.reason == "position overflow"
    assert ex.account.snapshot() == before
    retry = ex.place(Order("fits", "X", "Buy", 1, "FOK", 101), 11)
    assert retry[-1].status == "Filled"


def test_overflowing_amend_preserves_resting_order_and_available_depth():
    from backtester.core import Fill

    ex = exchange()
    ex.books["X"].apply(market(asks=((101, 1), (102, 1))).payload)
    ex.account.apply_fill(Fill("seed", "X", "Buy", 100, 2**63 - 2))
    original, = ex.place(Order("bid", "X", "Buy", 2, "Limit", 99), 10)
    before = ex.account.snapshot()
    rejected, = ex.amend("bid", 11, price=102)
    assert not rejected.accepted and rejected.reason == "position overflow"
    assert ex.account.snapshot() == before and ex.orders["bid"] == original
    assert ex.amend("bid", 12, price=101, quantity=1)[-1].status == "Filled"
