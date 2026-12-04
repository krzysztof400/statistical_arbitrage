"""Run a C++ strategy against the deterministic exchange simulator."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from ..core import Fill, LinearAccount, Order
from ..core.latency import LatencySpec
from ..data.cache import PARSER_VERSION
from ..data.models import BookUpdate
from ..data.parser import Instrument, checked_integer
from ..data.reader import iter_merged_events
from ..data.serialization import canonical, sha256_file
from .engine_transport import EngineProcess, EngineProtocolError, PROTOCOL_VERSION
from .reports import write_report
from .runner import BacktestRunner
from .strategy import BookView

FIXTURE_TYPES = ("IOC", "Limit", "PostOnly")


def read_engine_instruments(config):
    if (config["schema_version"], config["venue"], config["category"]) != (1, "bybit", "linear"):
        raise ValueError("expected v1 linear engine instruments")
    instruments = {}
    for row in config["instruments"]:
        inst = Instrument.from_strings(
            row["symbol"], row["tick_size"], row["qty_step"], min_qty=row.get("min_qty", "0"),
            max_qty=row.get("max_qty"), min_notional=row.get("min_notional", "0"),
            quote_coin=row["quote_coin"], settle_coin=row["settle_coin"],
        )
        instruments[inst.symbol] = inst
    if len(instruments) != 2 or len(config["instruments"]) != 2:
        raise ValueError("expected two distinct replay instruments")
    return instruments


@dataclass(frozen=True, slots=True)
class _BookDelivery:
    view: BookView
    update: BookUpdate | None
    time_ns: int


class _EngineStrategy:
    def __init__(self, process, fixture=None):
        self.process, self.fixture = process, fixture
        self.submitted, self.rejected = [], []
        self.fill_count = 0

    def _exchange(self, channel, event):
        now = self.gateway.now()
        response = self.process.exchange(channel, now, event)
        if self.fixture is None:
            self.rejected.extend({"time_ns": now, **row} for row in response.get("rejections", ()))
        elif "reject" in response:
            self.rejected.append({"time_ns": now, "reason": response["reject"]})
        order_type = "IOC" if self.fixture is None else self.fixture.get("order_type", "IOC")
        for command in response["commands"]:
            if command["action"] != "create":
                raise EngineProtocolError(f"unexpected engine command: {command['action']}")
            self.submitted.append({"time_ns": now, **command})
            self.gateway.send_order(Order(command["id"], command["symbol"], command["side"],
                                          command["lots"], order_type,
                                          command["price"], command["reduce_only"]))
        return response

    def on_start(self, context):
        self.gateway = context.gateway
        start = {"kind": "start"}
        if self.fixture is None:
            start["market_cutoff_ns"] = self.gateway.runner.market_cutoff_ns
        self.build = self._exchange("control", start)["build"]
        if self.fixture is not None and "timer_ns" in self.fixture:
            self.gateway.set_timer("fixture", self.fixture["timer_ns"])

    def on_book_update(self, view, update, time_ns):
        if update is None:
            event = {"kind": "reset", "symbol": view.symbol}
        else:
            event = {"kind": "book", "symbol": view.symbol, "update_id": update.update_id,
                     "sequence": update.sequence, "snapshot": update.is_snapshot,
                     "bids": update.bids, "asks": update.asks}
            if self.fixture is None:
                event["exchange_time_ns"] = time_ns
        self._exchange("public", event)

    def on_trade(self, trade):
        pass

    def on_order_update(self, update):
        self._exchange("private", {"kind": "order", "id": update.order_id,
                                  "status": update.status, "filled": update.filled})

    def on_fill(self, fill: Fill):
        self.fill_count += 1
        self._exchange("private", {"kind": "fill", "id": fill.order_id,
                                  "execution_id": str(self.fill_count), "price": fill.price,
                                  "lots": fill.quantity, "maker": fill.liquidity == "maker"})

    def on_timer(self, timer_id):
        self._exchange("control", {"kind": "timer"})

    def on_end(self, context):
        self.state = self._exchange("control", {"kind": "stop"})["result"]
        self.process.finish()


class _EngineRunner(BacktestRunner):
    def __init__(self, *args, processing_ns=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.processing_ns = checked_integer(processing_ns, label="processing_ns")
        self.available_ns = 0

    def _strategy_event(self, kind, payload):
        if kind == "strategy_work":
            super()._strategy_event(*payload)
        elif self.processing_ns:
            self.available_ns = checked_integer(
                max(self.available_ns, self.now_ns) + self.processing_ns, label="engine completion time",
            )
            self.events.push(self.available_ns, "strategy_work", (kind, payload))
        else:
            super()._strategy_event(kind, payload)

    def _schedule_book(self, time_ns, book, update):
        delivery = _BookDelivery(BookView.from_book(book), update, time_ns)
        self.events.push(self.md_channel.arrival(time_ns), "deliver", delivery)

    def _deliver(self, payload):
        if isinstance(payload, _BookDelivery):
            view = payload.view
            self._delivered.append((self.now_ns, "BookView"))
            self.strategy_books[view.symbol] = view
            self.strategy.on_book_update(view, payload.update, payload.time_ns)
        else:
            super()._deliver(payload)


def _verify_state(state, runner, result):
    if (state["shutdown"] != "stopped" or state["fills"] != len(result.fills)
            or Fraction(state["cash"]) != result.account.cash):
        raise EngineProtocolError("engine shutdown, cash or fill count differs from exchange")
    expected = {order_id: {"status": update.status, "filled": update.filled,
                           "price": update.order.price, "lots": update.order.quantity}
                for order_id, update in runner.exchange.orders.items()}
    if expected != state["orders"]:
        raise EngineProtocolError("engine order states differ from exchange")
    if set(state["positions"]) != set(result.account.positions):
        raise EngineProtocolError("engine positions differ from exchange")
    for symbol, position in result.account.positions.items():
        remote = state["positions"][symbol]
        if (remote["lots"] != position.position or Fraction(remote["basis"]) != position.basis
                or Fraction(remote["fees"]) != position.fees or Fraction(remote["realized_pnl"]) != position.realized_pnl):
            raise EngineProtocolError(f"engine ledger differs from exchange for {symbol}")


def run_engine_replay(binary, config, events, *, timeout=10, seed=0, market_data_latency=LatencySpec(),
                      order_latency=LatencySpec(), ack_latency=LatencySpec(), end_time_ns=None,
                      max_events=1_000_000, fill_model="trade_through", processing_ns=0):
    """Drive an installed bot executable with already normalized recorded events."""
    if config["mode"] != "replay":
        raise ValueError("engine config mode must be replay")
    instruments = read_engine_instruments(config)
    name = config.get("strategy", "fixture")
    fixture = None
    if name == "fixture" and "fixed_pair" not in config:
        fixture = params = config["fixture_order"]
        if fixture.get("order_type", "IOC") not in FIXTURE_TYPES:
            raise ValueError("unsupported replay fixture order type")
        if fixture["symbol"] not in instruments or fixture["side"] not in ("Buy", "Sell") or not fixture["id"]:
            raise ValueError("invalid replay fixture intent")
        for key in ("price", "lots"):
            checked_integer(fixture[key], minimum=1, label=key)
    elif name == "fixed_pair" and "fixture_order" not in config:
        params = config["fixed_pair"]
    else:
        raise ValueError("unknown or conflicting engine strategy config")
    account = LinearAccount(config["initial_cash"], instruments=instruments,
                            maker_bps=config["maker_bps"], taker_bps=config["taker_bps"])
    binary = Path(binary).resolve(strict=True)
    binary_hash = sha256_file(binary)
    with tempfile.TemporaryDirectory(prefix="arb-engine-") as directory:
        config_file = Path(directory) / "engine.json"
        config_file.write_bytes(canonical(config))
        with EngineProcess(binary, config_file, timeout=timeout) as process:
            strategy = _EngineStrategy(process, fixture)
            runner = _EngineRunner(
                lambda: strategy, account=account, seed=seed, market_data_latency=market_data_latency,
                order_latency=order_latency, ack_latency=ack_latency, end_time_ns=end_time_ns,
                max_events=max_events, fill_model=fill_model, strategy_parameters=params, processing_ns=processing_ns,
            )
            result = runner.run(events)
    _verify_state(strategy.state, runner, result)
    if sha256_file(binary) != binary_hash:
        raise EngineProtocolError("engine executable changed during replay")
    evidence = "fixed_pair_strategy" if fixture is None else "execution_fixture"
    engine = {"protocol_version": PROTOCOL_VERSION, "build": strategy.build, "evidence": evidence,
              "binary_sha256": binary_hash, "config": config, "state": strategy.state,
              "commands": strategy.submitted, "risk_rejections": strategy.rejected}
    resolved = {**result.report.resolved_config, "processing_ns": processing_ns,
                "strategy": name, "evidence": evidence}
    if fixture is None:
        resolved["market_cutoff_ns"] = runner.market_cutoff_ns
        resolved["evaluation_start_ns"] = strategy.state["strategy"]["evaluation_start_ns"]
    return replace(result, report=replace(result.report, resolved_config=resolved, engine=engine))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True, help="engine replay configuration")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--matrix", type=Path, help="JSON array of named configuration and latency cases")
    parser.add_argument("--initial-session", help="explicit session ID for clipped recordings")
    parser.add_argument("--schema-version", type=int, choices=(1, 2), default=1)
    parser.add_argument("--git-commit", help="source revision for the report manifest")
    parser.add_argument("--equity-interval-ns", type=int, default=1_000_000_000)
    parser.add_argument("recordings", type=Path, nargs="+")
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text())
    matrix = json.loads(args.matrix.read_text()) if args.matrix else [{"name": "default"}]
    names = [case["name"] for case in matrix]
    if not names or len(set(names)) != len(names) or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", n) for n in names):
        parser.error("matrix cases require unique alphanumeric names with optional hyphens or underscores")
    destinations = [args.output / name if args.matrix else args.output for name in names]
    for destination in destinations:
        if destination.exists():
            raise FileExistsError(destination)
    commit = args.git_commit or subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent, text=True,
    ).strip()
    provenance = {
        "git_commit": commit, "parser_version": PARSER_VERSION, "input_schema_version": args.schema_version,
        "input_hashes": [sha256_file(path) for path in args.recordings],
    }
    events = tuple(iter_merged_events(args.recordings, read_engine_instruments(config),
                                      initial_session=args.initial_session, schema_version=args.schema_version,
                                      select_instruments=True))
    normalized_hash = hashlib.sha256()
    for event in events:
        normalized_hash.update(canonical(event))
    provenance["normalized_sha256"] = normalized_hash.hexdigest()
    for case, destination in zip(matrix, destinations):
        name = config.get("strategy", "fixture")
        key = "fixed_pair" if name == "fixed_pair" else "fixture_order"
        other = "fixture_order" if key == "fixed_pair" else "fixed_pair"
        if other in case:
            parser.error(f"matrix case cannot change strategy from {name}")
        resolved = {**config, key: {**config[key], **case.get(key, {})}}
        latency = {name: LatencySpec(value_ns=checked_integer(case.get(name + "_ns", 0), label=name))
                   for name in ("market_data_latency", "order_latency", "ack_latency")}
        result = run_engine_replay(args.engine, resolved, events, **latency, seed=case.get("seed", 0),
                                   fill_model=case.get("fill_model", "trade_through"),
                                   processing_ns=case.get("processing_ns", 0))
        write_report(destination, result.report, provenance=provenance, equity_interval_ns=args.equity_interval_ns)


if __name__ == "__main__":
    main()
