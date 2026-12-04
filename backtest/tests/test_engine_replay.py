import json
import os
from pathlib import Path
import time

import pytest

from backtester.core.latency import LatencySpec
from backtester.data.models import BookUpdate, NormalizedEvent, Trade
from backtester.research.engine_replay import run_engine_replay
from backtester.research.engine_transport import EngineProcess, EngineProtocolError
from backtester.research.reports import write_report

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "backtest/configs/engine-replay.json"


@pytest.fixture
def binary():
    path = Path(os.environ.get("ARB_REPLAY_BOT", ROOT / "build/engine/src/bot"))
    if not path.is_file():
        pytest.skip("build the C++ engine or set ARB_REPLAY_BOT")
    return path


def book(time_ns, index, symbol, bids, asks, *, snapshot=True):
    return NormalizedEvent(time_ns, time_ns, "book", index,
                           BookUpdate(symbol, index, index, snapshot, bids, asks), line_no=index)


def fixture_books():
    return (
        book(1_000, 1, "BBBUSDT", ((40, 2),), ((41, 2),)),
        book(1_001, 2, "AAAUSDT", ((200, 3),), ((201, 4), (202, 5))),
    )


def test_engine_orders_and_reports_survive_host_delay(binary, tmp_path, monkeypatch):
    config = json.loads(CONFIG.read_text())
    config["fixture_order"].update(price=202, lots=10)
    latency = dict(market_data_latency=LatencySpec(value_ns=11),
                   order_latency=LatencySpec(value_ns=7), ack_latency=LatencySpec(value_ns=53))
    first = run_engine_replay(binary, config, fixture_books(), **latency)
    round_trip = EngineProcess._round_trip

    def fragmented_host_schedule(self, request, deadline):
        response = round_trip(self, request, deadline)
        time.sleep(0.001 * (self.barrier % 3))
        return response

    monkeypatch.setattr(EngineProcess, "_round_trip", fragmented_host_schedule)
    second = run_engine_replay(binary, config, fixture_books(), **latency)
    assert first == second
    assert [(fill.price, fill.quantity) for fill in first.fills] == [(201, 4), (202, 5)]
    assert first.report.fills[0]["decision_time_ns"] == 1012
    assert first.report.fills[0]["time_ns"] == 1019
    assert first.report.resolved_config["report_end_ns"] == 1072
    assert first.report.engine["state"]["orders"]["paper-1"]["status"] == "Cancelled"
    provenance = dict(git_commit="fixture", input_hashes=["fixture"], parser_version=1)
    left = write_report(tmp_path / "left", first.report, provenance=provenance, equity_interval_ns=10)
    right = write_report(tmp_path / "right", second.report, provenance=provenance, equity_interval_ns=10)
    assert left == right
    assert "engine.json" in left["artifacts"]


def test_timer_sees_delta_and_pending_feedback_drains(binary):
    config = json.loads(CONFIG.read_text())
    config["fixture_order"]["timer_ns"] = 1020
    events = (*fixture_books(), book(1002, 3, "AAAUSDT", (), ((201, 0), (200, 0)), snapshot=False),
              book(1003, 4, "AAAUSDT", (), ((201, 6),), snapshot=False))
    result = run_engine_replay(binary, config, events, end_time_ns=1020, ack_latency=LatencySpec(value_ns=15))
    assert result.report.engine["commands"][0]["time_ns"] == 1020
    assert result.delivered_events[-1] == (1035, "OrderUpdate")
    assert result.fills[0].price == 201


def test_recorded_disconnect_invalidates_both_engine_books(binary):
    config = json.loads(CONFIG.read_text())
    config["fixture_order"]["timer_ns"] = 1020
    events = (*fixture_books(), NormalizedEvent(1002, 1002, "disconnected", 3, line_no=3))
    result = run_engine_replay(binary, config, events, end_time_ns=1020)
    assert result.fills == ()
    assert result.report.engine["commands"] == []


def test_resting_fixture_receives_maker_execution(binary):
    config = json.loads(CONFIG.read_text())
    config["fixture_order"].update(price=200, lots=2, order_type="PostOnly")
    trade = Trade("AAAUSDT", 1010, "Sell", 199, 2, "trade-1")
    events = (*fixture_books(), NormalizedEvent(1010, 1010, "trade", 3, trade, line_no=3))
    result = run_engine_replay(binary, config, events)
    assert [(fill.price, fill.quantity, fill.liquidity) for fill in result.fills] == [(200, 2, "maker")]
    assert result.report.engine["state"]["orders"]["paper-1"]["status"] == "Filled"


def test_replayed_fence_is_rejected_by_engine(binary):
    with EngineProcess(binary, CONFIG) as engine:
        engine.exchange("control", 0, {"kind": "start"})
        engine.fences["control"] = 0
        with pytest.raises(EngineProtocolError, match="invalid replay barrier or channel fence"):
            engine.exchange("control", 1, {"kind": "timer"})


def test_virtual_worker_queue_changes_decision_and_execution_time(binary):
    config = json.loads(CONFIG.read_text())
    events = (*fixture_books(), book(1003, 3, "AAAUSDT", (), ((201, 0), (202, 5)), snapshot=False))
    baseline = run_engine_replay(binary, config, events)
    loaded = run_engine_replay(binary, config, events, processing_ns=5)
    assert baseline.fills[0].price == 201
    assert loaded.report.engine["commands"][0]["time_ns"] == 1010
    assert loaded.fills == ()
    assert loaded.report.engine["state"]["orders"]["paper-1"]["status"] == "Cancelled"


def test_native_fixture_matches_python_reference(binary):
    from backtester.core import LinearAccount, Order
    from backtester.research.engine_replay import read_engine_instruments
    from backtester.research.runner import BacktestRunner

    config = json.loads(CONFIG.read_text())
    order = config["fixture_order"]

    class ReferenceFixture:
        def on_start(self, context):
            self.gateway = context.gateway
            self.sent = False

        def on_book(self, symbol, book):
            if book.valid and symbol == order["symbol"] and book.best_ask <= order["price"] and not self.sent:
                self.sent = True
                self.gateway.send_order(Order(order["id"], symbol, "Buy", order["lots"], "IOC", order["price"]))

        def on_trade(self, trade):
            pass

        def on_fill(self, fill):
            pass

        def on_order_update(self, update):
            pass

        def on_end(self, context):
            pass

    account = LinearAccount(config["initial_cash"], instruments=read_engine_instruments(config),
                            maker_bps=config["maker_bps"], taker_bps=config["taker_bps"])
    latency = dict(market_data_latency=LatencySpec(value_ns=3),
                   order_latency=LatencySpec(value_ns=2), ack_latency=LatencySpec(value_ns=5))
    reference = BacktestRunner(ReferenceFixture, account=account, **latency).run(fixture_books())
    native = run_engine_replay(binary, config, fixture_books(), **latency)
    assert (reference.order_updates, reference.fills, reference.account, reference.delivered_events) == (
        native.order_updates, native.fills, native.account, native.delivered_events,
    )


def test_engine_cli_writes_named_matrix_runs_from_recording(binary, tmp_path):
    import gzip

    from backtester.research.engine_replay import main

    recording = tmp_path / "market.jsonl.gz"
    with gzip.open(recording, "wt") as file:
        for index, (symbol, bid, ask) in enumerate((("BBBUSDT", "10", "10.25"), ("OTHERUSDT", "1", "2"),
                                                    ("AAAUSDT", "100", "100.5")), 1):
            frame = {"topic": f"orderbook.1.{symbol}", "type": "snapshot", "cts": index,
                     "data": {"s": symbol, "u": 1, "seq": 1, "b": [[bid, "0.1"]], "a": [[ask, "0.1"]]}}
            file.write(f"{index * 1_000_000}\t{json.dumps(frame)}\n")
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps([{"name": "baseline"}, {"name": "latency", "ack_latency_ns": 10}]))
    output = tmp_path / "runs"
    main(["--engine", str(binary), "--config", str(CONFIG), "--output", str(output),
          "--matrix", str(matrix), "--initial-session", "fixture", "--git-commit", "fixture", str(recording)])
    first = json.loads((output / "baseline" / "manifest.json").read_text())
    second = json.loads((output / "latency" / "manifest.json").read_text())
    assert first["normalized_sha256"] == second["normalized_sha256"]
    assert first["artifacts"]["fills.parquet"] == second["artifacts"]["fills.parquet"]
    assert json.loads((output / "baseline" / "engine.json").read_text())["state"]["fills"] == 1
