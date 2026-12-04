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


@pytest.fixture
def pair_config():
    config = json.loads((CONFIG.parent / "fixed-pair-replay.json").read_text())
    config["fixed_pair"].update(warmup_ns=0, evaluation_interval_ns=5, unwind_timeout_ns=20)
    return config


def pair_book(time_ns, index, symbol, bid, ask, *, bid_lots=5, ask_lots=5):
    return book(time_ns, index, symbol, ((bid, bid_lots),), ((ask, ask_lots),))


@pytest.mark.parametrize(("signal", "side_a", "side_b"), [
    ((190, 192), "Buy", "Sell"), ((210, 212), "Sell", "Buy"),
])
def test_fixed_pair_warmup_size_entry_exit_and_reports(binary, pair_config, tmp_path, signal, side_a, side_b):
    pair_config["fixed_pair"]["warmup_ns"] = 10
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42),
        pair_book(101, 2, "AAAUSDT", *signal),
        pair_book(110, 3, "AAAUSDT", *signal),
        pair_book(111, 4, "AAAUSDT", *signal),
        pair_book(130, 5, "AAAUSDT", 200, 202),
    )
    result = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=3))
    engine = result.report.engine
    assert [(row["time_ns"], row["side"], row["lots"], row["reduce_only"]) for row in engine["commands"]] == [
        (111, side_a, 3, False), (111, side_b, 2, False),
        (130, side_b, 3, True), (130, side_a, 2, True),
    ]
    assert len(result.fills) == 4
    assert all(position.position == 0 for position in result.account.positions.values())
    assert engine["state"]["strategy"]["phase"] == "flat"
    provenance = dict(git_commit="fixture", input_hashes=["fixture"], parser_version=1)
    report = write_report(tmp_path / "pair", result.report, provenance=provenance, equity_interval_ns=1)
    assert report["equity_start_ns"] == "111"
    assert json.loads((tmp_path / "pair/metrics.json").read_text())["evidence"] == "fixed_pair_strategy"
    repeated = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=3))
    assert write_report(tmp_path / "repeat", repeated.report, provenance=provenance, equity_interval_ns=1) == report


def test_fixed_pair_waits_for_both_legs_and_retries_partial_unwind(binary, pair_config):
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42, bid_lots=1),
        pair_book(101, 2, "AAAUSDT", 190, 192, bid_lots=1),
        pair_book(115, 3, "AAAUSDT", 190, 192),
        pair_book(140, 4, "BBBUSDT", 40, 42),
    )
    result = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=4))
    commands = result.report.engine["commands"]
    assert [(r["time_ns"], r["symbol"], r["lots"], r["reduce_only"]) for r in commands] == [
        (101, "AAAUSDT", 3, False), (101, "BBBUSDT", 2, False),
        (105, "AAAUSDT", 3, True), (105, "BBBUSDT", 1, True),
        (115, "AAAUSDT", 2, True),
    ]
    status = result.report.engine["state"]["strategy"]
    assert (status["phase"], status["incomplete_batches"], status["unwind_attempts"]) == ("halted", 1, 2)
    assert all(position.position == 0 for position in result.account.positions.values())


def test_fixed_pair_unwinds_after_local_second_leg_rejection(binary, pair_config):
    pair_config["risk"]["max_gross"] = "0.31"
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42),
        pair_book(101, 2, "AAAUSDT", 190, 192),
        pair_book(120, 3, "AAAUSDT", 190, 192),
    )
    result = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=2))
    engine = result.report.engine
    assert [(row["id"], row["reduce_only"]) for row in engine["commands"]] == [
        ("pair-1", False), ("pair-3", True),
    ]
    assert engine["risk_rejections"] == [{"time_ns": 101, "id": "pair-2", "reason": "gross_or_margin_limit"}]
    assert result.account.positions["AAAUSDT"].position == 0
    assert engine["state"]["strategy"]["phase"] == "halted"


def test_fixed_pair_unwinds_after_exchange_rejection(binary, pair_config):
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42),
        pair_book(101, 2, "AAAUSDT", 190, 192),
        pair_book(105, 3, "BBBUSDT", 42, 42),
        pair_book(120, 4, "BBBUSDT", 40, 42),
        pair_book(140, 5, "AAAUSDT", 190, 192),
    )
    result = run_engine_replay(binary, pair_config, events, order_latency=LatencySpec(value_ns=10))
    engine = result.report.engine
    assert engine["state"]["orders"]["pair-2"]["status"] == "Rejected"
    assert engine["commands"][-1]["time_ns"] == 120
    assert engine["commands"][-1]["reduce_only"]
    assert result.account.positions["AAAUSDT"].position == 0


def test_fixed_pair_keeps_residual_when_recovery_expires(binary, pair_config):
    pair_config["fixed_pair"]["unwind_timeout_ns"] = 10
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42, bid_lots=1),
        pair_book(101, 2, "AAAUSDT", 190, 192, bid_lots=1),
        pair_book(115, 3, "AAAUSDT", 190, 192),
    )
    result = run_engine_replay(binary, pair_config, events)
    state = result.report.engine["state"]
    assert state["strategy"]["phase"] == "halted"
    assert state["strategy"]["unwind_attempts"] == 1
    assert state["positions"]["AAAUSDT"]["lots"] == 2


def test_fixed_pair_drains_late_feedback_without_forced_exit(binary, pair_config, tmp_path):
    events = (pair_book(100, 1, "BBBUSDT", 40, 42), pair_book(101, 2, "AAAUSDT", 190, 192))
    result = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=100))
    assert len(result.fills) == 2
    assert result.report.engine["state"]["strategy"]["phase"] == "open"
    assert result.account.positions["AAAUSDT"].position == 3
    assert result.account.positions["BBBUSDT"].position == -2
    write_report(tmp_path / "open", result.report,
                 provenance=dict(git_commit="fixture", input_hashes=["fixture"], parser_version=1),
                 equity_interval_ns=1)
    exposure = json.loads((tmp_path / "open/metrics.json").read_text())["final_exposure"]
    assert exposure == {"gross_notional": "1351/4000", "net_notional": "941/4000",
                        "signed_notional_by_symbol": {"AAAUSDT": "573/2000", "BBBUSDT": "-41/800"}}


def test_fixed_pair_uses_source_age_and_restarts_warmup_after_gap(binary, pair_config, tmp_path):
    pair_config["fixed_pair"].update(warmup_ns=5, max_book_age_ns=8)
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42),
        pair_book(101, 2, "AAAUSDT", 190, 192),
        pair_book(105, 3, "AAAUSDT", 190, 192),
        pair_book(109, 4, "BBBUSDT", 40, 42),
        pair_book(110, 5, "AAAUSDT", 190, 192),
        pair_book(113, 6, "AAAUSDT", 190, 192),
    )
    result = run_engine_replay(binary, pair_config, events, market_data_latency=LatencySpec(value_ns=3),
                               end_time_ns=120)
    assert result.fills == ()
    status = result.report.engine["state"]["strategy"]
    assert status["evaluation_start_ns"] is None
    assert status["invalid_or_stale_ns"] > 0
    manifest = write_report(tmp_path / "warmup", result.report,
                            provenance=dict(git_commit="fixture", input_hashes=["fixture"], parser_version=1))
    assert manifest["equity_start_ns"] is None


@pytest.mark.parametrize(("key", "value"), [
    ("symbols", ["AAAUSDT", "AAAUSDT"]), ("hedge_ratio", "0.1"),
    ("entry_threshold", "0.5"), ("evaluation_interval_ns", 0), ("max_book_age_ns", 1000000001),
])
def test_fixed_pair_rejects_invalid_startup_parameters(binary, pair_config, key, value):
    pair_config["fixed_pair"][key] = value
    with pytest.raises(EngineProtocolError, match="invalid fixed-pair"):
        run_engine_replay(binary, pair_config, ())


def test_fixed_pair_unwinds_partial_exit(binary, pair_config):
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42),
        pair_book(101, 2, "AAAUSDT", 190, 192),
        pair_book(110, 3, "AAAUSDT", 200, 202, bid_lots=1),
        pair_book(115, 4, "AAAUSDT", 200, 202),
        pair_book(125, 5, "BBBUSDT", 40, 42),
    )
    result = run_engine_replay(binary, pair_config, events)
    engine = result.report.engine
    assert [(row["time_ns"], row["symbol"], row["lots"], row["reduce_only"]) for row in engine["commands"]] == [
        (101, "AAAUSDT", 3, False), (101, "BBBUSDT", 2, False),
        (110, "AAAUSDT", 3, True), (110, "BBBUSDT", 2, True),
        (110, "AAAUSDT", 2, True), (115, "AAAUSDT", 2, True),
    ]
    assert engine["state"]["strategy"]["phase"] == "halted"
    assert result.account.positions["AAAUSDT"].position == 0


def test_fixed_pair_preserves_one_leg_when_feedback_crosses_cutoff(binary, pair_config):
    events = (
        pair_book(100, 1, "BBBUSDT", 40, 42, bid_lots=1),
        pair_book(101, 2, "AAAUSDT", 190, 192),
    )
    result = run_engine_replay(binary, pair_config, events, ack_latency=LatencySpec(value_ns=4), end_time_ns=120)
    engine = result.report.engine
    assert result.report.resolved_config["market_cutoff_ns"] == 101
    assert engine["state"]["strategy"]["phase"] == "unwinding"
    assert engine["state"]["strategy"]["unwind_attempts"] == 0
    assert engine["state"]["positions"]["AAAUSDT"]["lots"] == 3
    assert engine["state"]["positions"]["BBBUSDT"]["lots"] == -1


def test_fixed_pair_paper_threaded_matches_reference(binary, pair_config, tmp_path):
    import subprocess

    pair_config["mode"] = "paper"
    pair_config["snapshots"] = [
        {"symbol": "BBBUSDT", "time_ns": 100, "bid": [40, 5], "ask": [42, 5]},
        {"symbol": "AAAUSDT", "time_ns": 101, "bid": [190, 5], "ask": [192, 5]},
        {"symbol": "AAAUSDT", "time_ns": 110, "bid": [200, 5], "ask": [202, 5]},
    ]
    config = tmp_path / "paper.json"
    config.write_text(json.dumps(pair_config))
    args = [binary, "--config", config]
    reference = json.loads(subprocess.check_output(args))
    assert json.loads(subprocess.check_output([*args, "--threaded"])) == reference
    assert reference["fills"] == 4
    assert reference["strategy_phase"] == "flat"


def test_fixed_pair_cli_matrix_keeps_parameters_fixed_per_run(binary, pair_config, tmp_path):
    import gzip

    from backtester.research.engine_replay import main

    config = tmp_path / "pair.json"
    config.write_text(json.dumps(pair_config))
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps([{"name": "baseline"},
                                  {"name": "wide", "fixed_pair": {"entry_threshold": "10"}}]))
    recording = tmp_path / "market.jsonl.gz"
    with gzip.open(recording, "wt") as file:
        for index, (symbol, bid, ask) in enumerate((
            ("BBBUSDT", "10", "10.5"), ("AAAUSDT", "95", "96"), ("AAAUSDT", "100", "101"),
        ), 1):
            frame = {"topic": f"orderbook.1.{symbol}", "type": "snapshot", "cts": index,
                     "data": {"s": symbol, "u": 1, "seq": 1, "b": [[bid, "0.1"]], "a": [[ask, "0.1"]]}}
            file.write(f"{index * 1_000_000}\t{json.dumps(frame)}\n")
    output = tmp_path / "runs"
    main(["--engine", str(binary), "--config", str(config), "--output", str(output), "--matrix", str(matrix),
          "--initial-session", "fixture", "--git-commit", "fixture", str(recording)])
    first = json.loads((output / "baseline/engine.json").read_text())
    second = json.loads((output / "wide/engine.json").read_text())
    assert first["evidence"] == second["evidence"] == "fixed_pair_strategy"
    assert first["config"]["fixed_pair"]["entry_threshold"] == "3"
    assert second["config"]["fixed_pair"]["entry_threshold"] == "10"
    assert first["state"]["fills"] == 4
    assert second["state"]["fills"] == 0
