"""Runner-independent artifact writer and exact financial metrics.

Adapters supply ordered exchange-time rows. Int64 times/prices/lots are Parquet
integers; monetary values are reduced rational strings. JSON config is valid YAML.
"""
from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
import platform
import shutil
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

from ..data.parser import INT64_MAX
from ..data.serialization import canonical, sha256_file, value

REPORT_VERSION = 2
SCHEMAS = {
    "orders": pa.schema([(n, t) for n, t in [
        ("time_ns", pa.int64()), ("order_id", pa.string()), ("symbol", pa.string()),
        ("side", pa.string()), ("quantity", pa.int64()), ("price", pa.int64()),
        ("order_type", pa.string()), ("reduce_only", pa.bool_()),
        ("status", pa.string()), ("action", pa.string()), ("accepted", pa.bool_()),
        ("filled", pa.int64()), ("remaining", pa.int64()), ("reason", pa.string()),
        ("ret_code", pa.int64()), ("rejected_values", pa.string())]]),
    "fills": pa.schema([(n, t) for n, t in [
        ("time_ns", pa.int64()), ("order_id", pa.string()), ("symbol", pa.string()),
        ("side", pa.string()), ("price", pa.int64()), ("quantity", pa.int64()),
        ("liquidity", pa.string()), ("decision_time_ns", pa.int64()),
        ("decision_mid", pa.string()), ("execution_mid", pa.string())]]),
    "equity": pa.schema([("time_ns", pa.int64()), ("cash", pa.string()),
                         ("equity", pa.string()), ("realized_pnl", pa.string()),
                         ("unrealized_pnl", pa.string()), ("fees", pa.string()), ("funding", pa.string())]),
    "book_gaps": pa.schema([("time_ns", pa.int64()), ("symbol", pa.string()),
                            ("reason", pa.string()), ("previous_update_id", pa.int64()),
                            ("received_update_id", pa.int64())]),
    "mids": pa.schema([("time_ns", pa.int64()), ("symbol", pa.string()), ("mid", pa.string())]),
}


@dataclass(frozen=True, slots=True)
class ReportData:
    resolved_config: dict
    orders: tuple[dict, ...]
    fills: tuple[dict, ...]
    equity: tuple[dict, ...]
    mids: tuple[dict, ...]
    quality: dict
    account: object
    status: str
    warnings: tuple[str, ...] = ()
    funding_payments: tuple = ()
    engine: dict | None = None


def fixed_equity(rows, interval_ns, end_ns, *, start_ns=0):
    if type(interval_ns) is not int or interval_ns <= 0:
        raise ValueError("equity interval must be a positive integer")
    if not rows or rows[0]["time_ns"] != 0:
        raise ValueError("equity trace requires initial state at time zero")
    times = [r["time_ns"] for r in rows]
    if times != sorted(times) or not 0 <= start_ns <= end_ns:
        raise ValueError("invalid equity timeline")
    # Keep output bounded even for accidentally tiny sample intervals.
    if (end_ns - start_ns) // interval_ns > 2_000_000:
        raise ValueError("equity sample budget exceeded")
    return [{**rows[bisect_right(times, t) - 1], "time_ns": t}
            for t in range(start_ns, end_ns + 1, interval_ns)]


def _risk_metrics(samples, interval_ns):
    equities = [None if row["equity"] is None else Fraction(row["equity"]) for row in samples]
    if any(e is None or e <= 0 for e in equities) or len(equities) < 2:
        return {"sharpe": None, "max_drawdown": None}
    peak, drawdown = equities[0], Fraction(0)
    for equity in equities:
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
    returns = [b / a - 1 for a, b in zip(equities, equities[1:])]
    mean = sum(returns, Fraction(0)) / len(returns)
    variance = (sum(((r - mean)**2 for r in returns), Fraction(0)) / (len(returns) - 1)
                if len(returns) > 1 else Fraction(0))
    sharpe = None
    if variance:
        with localcontext() as ctx:
            ctx.prec = 34
            def decimal(x):
                return Decimal(x.numerator) / Decimal(x.denominator)
            sharpe = str(decimal(mean) / decimal(variance).sqrt() *
                         (Decimal(31_536_000_000_000_000) / Decimal(interval_ns)).sqrt())
    return {"sharpe": sharpe, "max_drawdown": drawdown}


def calculate_metrics(data, samples, interval_ns):
    account, config = data.account, data.resolved_config
    instruments = config["instruments"]
    turnover = Fraction(0)
    requested, filled = {}, {}
    for row in data.orders:
        if row["accepted"] and row["quantity"] is not None:
            requested[row["order_id"]] = (row["symbol"], row["quantity"])
    slippage, slippage_weight = Fraction(0), Fraction(0)
    adverse = {str(h): {"sum": Fraction(0), "weight": 0, "observations": 0}
               for h in (1, 10, 60)}
    mid_series = {}
    for row in data.mids:
        series = mid_series.setdefault(row["symbol"], ([], []))
        series[0].append(row["time_ns"])
        series[1].append(None if row["mid"] is None else Fraction(row["mid"]))
    coverage_end = data.quality.get("observed_end_ns", data.quality["end_ns"])
    for row in data.fills:
        symbol, quantity = row["symbol"], row["quantity"]
        inst = instruments[symbol]
        scale = Fraction(inst["tick_size"]) * Fraction(inst["qty_step"])
        notional = row["price"] * quantity * scale
        turnover += notional
        filled[symbol] = filled.get(symbol, 0) + quantity
        direction = 1 if row["side"] == "Buy" else -1
        mid = None if row["decision_mid"] is None else Fraction(row["decision_mid"])
        if mid is not None:
            weight = mid * quantity * scale
            slippage += direction * (row["price"] - mid) * quantity * scale
            slippage_weight += weight
        if row["liquidity"] == "maker" and symbol in mid_series:
            times, mids = mid_series[symbol]
            base = row.get("execution_mid")
            if base is not None:
                base = Fraction(base)
            else:
                # Older adapters lack the causal midpoint. A same-time book
                # update could have occurred on either side of execution.
                at_fill = bisect_right(times, row["time_ns"]) - 1
                if at_fill >= 0 and times[at_fill] < row["time_ns"]:
                    base = mids[at_fill]
            for horizon, acc in adverse.items():
                target = row["time_ns"] + int(horizon) * 1_000_000_000
                at_target = bisect_right(times, target) - 1
                future = mids[at_target] if at_target >= 0 else None
                if coverage_end is not None and target <= coverage_end and base is not None and future is not None:
                    # Positive means an adverse move against the maker position.
                    acc["sum"] += -direction * (future - base) / base * quantity * 10000
                    acc["weight"] += quantity
                    acc["observations"] += 1
    requested_by_symbol = {}
    for symbol, quantity in requested.values():
        requested_by_symbol[symbol] = requested_by_symbol.get(symbol, 0) + quantity
    initial = config["initial_account"]
    initial_unrealized = initial["unrealized_pnl"]
    fees = account.fees - Fraction(initial["fees"])
    funding = account.funding - Fraction(initial["funding"])
    gross = (None if account.unrealized_pnl is None or initial_unrealized is None else
             account.realized_pnl + account.unrealized_pnl - Fraction(initial["realized_pnl"]) - Fraction(initial_unrealized))
    return {"schema_version": REPORT_VERSION, "status": data.status,
            "gross_pnl": gross, "net_pnl": None if gross is None else gross - fees + funding,
            "fees": fees, "funding": funding, "turnover": turnover,
            "equity_interval_ns": str(interval_ns), **_risk_metrics(samples, interval_ns),
            "fill_ratio_by_symbol": {s: Fraction(filled.get(s, 0), q) for s, q in sorted(requested_by_symbol.items()) if q},
            "slippage_bps": slippage * 10000 / slippage_weight if slippage_weight else None,
            "slippage_notional_coverage": slippage_weight,
            "adverse_selection_bps": {h: {"mean": acc["sum"] / acc["weight"] if acc["weight"] else None,
                                             "observations": acc["observations"]} for h, acc in adverse.items()}}


def _order_record(row):
    if row["accepted"]:
        return row
    invalid = {}
    record = row.copy()
    for field in ("quantity", "price", "remaining"):
        number = row.get(field)
        if number is not None and (type(number) is not int or not -2**63 <= number <= INT64_MAX):
            invalid[field] = str(number)
            record[field] = None
    if invalid:
        record["rejected_values"] = canonical(invalid).decode().strip()
    return record


def write_report(directory, data: ReportData, *, provenance: dict,
                 equity_interval_ns=1_000_000_000, observations=None):
    """Publish a new run directory atomically; never overwrite an existing run.

    provenance must identify git_commit, input_hashes and parser_version. Host,
    duration and output-location observations belong only in observations.json.
    """
    for key in ("git_commit", "input_hashes", "parser_version"):
        if key not in provenance:
            raise ValueError(f"missing provenance: {key}")
    if provenance["git_commit"] is None:
        raise ValueError("git commit provenance is required")
    for name, rows in (("orders", data.orders), ("fills", data.fills), ("mids", data.mids)):
        times = [row["time_ns"] for row in rows]
        if times != sorted(times):
            raise ValueError(f"unordered {name}")
    destination = Path(directory)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    horizon = data.resolved_config.get("report_end_ns", data.resolved_config["end_time_ns"])
    start = data.resolved_config.get("evaluation_start_ns", data.quality["start_ns"] or 0)
    if type(equity_interval_ns) is not int or equity_interval_ns <= 0:
        raise ValueError("equity interval must be a positive integer")
    samples = [] if start is None else fixed_equity(data.equity, equity_interval_ns, horizon, start_ns=start)
    metrics = calculate_metrics(data, samples, equity_interval_ns)
    header = {"fill_model": data.resolved_config["fill_model"],
              "latency": data.resolved_config["latency"], "funding": data.resolved_config["funding"],
              "invalid_book_ns": {s: str(q["invalid_ns"]) for s, q in data.quality["symbols"].items()},
              "crossed_book_count": sum(q["crossed_count"] for q in data.quality["symbols"].values()),
              "warnings": data.warnings}
    if "evidence" in data.resolved_config:
        header["evidence"] = metrics["evidence"] = data.resolved_config["evidence"]
    if header.get("evidence") == "fixed_pair_strategy":
        exposure = {}
        for symbol, position in data.account.positions.items():
            inst = data.resolved_config["instruments"][symbol]
            scale = Fraction(inst["tick_size"]) * Fraction(inst["qty_step"])
            exposure[symbol] = (Fraction(0) if not position.position else None if position.mark_price is None
                                else position.position * position.mark_price * scale)
        metrics["final_exposure"] = {
            "signed_notional_by_symbol": exposure,
            "gross_notional": None if None in exposure.values() else sum(map(abs, exposure.values())),
            "net_notional": None if None in exposure.values() else sum(exposure.values()),
        }
        header["strategy_outcome"] = data.engine["state"]["strategy"]
    temporary = Path(tempfile.mkdtemp(prefix=".report-", dir=destination.parent))
    try:
        for name, rows in (("orders", [_order_record(row) for row in data.orders]),
                           ("fills", data.fills), ("equity", samples),
                           ("book_gaps", data.quality["gaps"]), ("mids", data.mids)):
            table = pa.Table.from_pylist(value(rows), schema=SCHEMAS[name])
            pq.write_table(table, temporary / f"{name}.parquet", compression="NONE", use_dictionary=False,
                           write_statistics=False, row_group_size=4096)
        json_files = {"config.resolved.yaml": data.resolved_config, "metrics.json": metrics,
                      "header.json": header, "account.json": data.account,
                      "quality.json": data.quality, "funding.json": data.funding_payments}
        if data.engine is not None:
            json_files["engine.json"] = data.engine
        for name, obj in json_files.items():
            (temporary / name).write_bytes(canonical(obj))
        manifest = {"schema_version": REPORT_VERSION, **provenance,
                    "seed": data.resolved_config["seed"], "fill_model": header["fill_model"],
                    "equity_start_ns": str(start) if start is not None else None, "equity_end_ns": str(horizon),
                    "serializer": {"python": platform.python_version(), "pyarrow": pa.__version__,
                                   "json": "utf8-sorted-compact-v1", "parquet": "uncompressed-v1"},
                    "artifacts": {p.name: sha256_file(p) for p in sorted(temporary.iterdir())}}
        (temporary / "manifest.json").write_bytes(canonical(manifest))
        if observations is not None:
            (temporary / "observations.json").write_bytes(canonical(observations))
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return manifest
