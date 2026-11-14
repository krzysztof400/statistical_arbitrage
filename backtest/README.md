# Statistical Arbitrage Backtester

Deterministic Python primitives for replaying Bybit USDT linear-perpetual order-book data and testing research strategies.

The target time/scale/ordering rules and shared fixtures are defined in
[`../docs/contracts.md`](../docs/contracts.md). The reader converts exchange milliseconds to nanoseconds, anchors connection
markers to their session, and validates the complete dataset before replay. See [known gaps](../docs/status.md).

## Status

Implemented:

- JSONL.gz recorder parsing, including concatenated gzip members
- Integer tick and lot normalization from instrument metadata
- Atomic snapshot/delta books with monotonic ID checks and crossed/empty invalidation
- Offline total ordering and session/reset-aware overlap deduplication
- Stable virtual event queue and seeded latency distributions
- Taker matching for market, limit, IOC, FOK, and post-only orders
- Shadow consumption between recorded book updates
- Explicit optimistic, trade-through, and queue maker fill models
- Exact per-symbol scaled USDT positions, rational cost basis, PnL, funding and fees
- Instrument validation, token-bucket rate limits, and an integrated taker exchange
- Validated delayed research runner with immutable order states, ack/fill latency,
  timers, cancel/amend, resting remainders and end-of-data cancellation

Not yet implemented from `plan.md`: normalized Parquet caching, full margin/liquidation handling, output metrics/artifacts, sweep and walk-forward runners, and Bybit-compatible REST/WebSocket server mode.

## Setup

Python 3.11+ and `uv` are required.

```bash
cd backtest
uv sync --locked --dev
uv run --locked pytest -q
```

After syncing, `./.venv/bin/python -m pytest -q` also works offline. For a fresh
environment check and tool versions, see the [setup baseline](../docs/setup-baseline.md).
The suite covers current primitives and runtime B01 replay/book conformance
and B02 exact accounting against shared golden fixtures, plus B03 lifecycle tests. Package discovery includes only `backtester*`.

## Input format

Recorder files are gzip-compressed JSONL. Each line contains:

```text
<recv_ns>\t<raw Bybit JSON message>
```

Create instrument metadata with exact decimal strings:

```python
from backtester import Instrument

instruments = {
    "BTCUSDT": Instrument.from_strings(
        "BTCUSDT",
        tick_size="0.5",
        qty_step="0.001",
    ),
}
```

Parse a file or merge multiple files by exchange time:

```python
from backtester.data.reader import iter_events, iter_merged_events

for event in iter_events("data/raw/bybit_linear_20261012_10.jsonl.gz", instruments, initial_session="clipped-0"):
    print(event.time_ns, event.kind)

for event in iter_merged_events(paths, instruments, initial_session="clipped-0"):
    process(event)
```

Paths define recorder order; file rotation does not start a session. Omit
`initial_session` when the input starts with a connected marker. Clipped input
must name its initial session explicitly. The reader materializes and validates
all input before sorting; it is not a bounded-memory streaming merge.

Ambiguous legacy overlaps require explicit `sessions` and `source_mapping`.
Mapping keys are physical `(file_order, one_based_line)` coordinates; values are
`(logical_file_order, logical_line, session_order)`. Map each copy to its original
logical coordinate and include every physical line. Independent recorder streams
must be selected separately. `ReplayDiagnostics` counts duplicates, ignored
messages and implicit closes. `parse_record` alone returns unanchored markers;
use the reader for session-aware replay.

Both `u` and `seq` must increase on deltas. Nonconsecutive IDs are accepted by
default; `LocalBook(..., continuity="strict_consecutive")` is an optional diagnostic.
Invalidation clears executable levels and requires a fresh two-sided uncrossed
snapshot. The runner delivers immutable invalidations and resets shadow consumption on
snapshots and invalidations, or only touched side/price levels on accepted deltas.

## Minimal research strategy

Strategies receive immutable delayed `BookView` snapshots. They do not receive the exchange book or the input reader.

```python
from backtester.core import LatencySpec, Order
from backtester.research import BacktestRunner

class BuyAtAsk:
    def on_start(self, ctx):
        self.ctx = ctx

    def on_book(self, symbol, book):
        if book.valid and book.best_ask is not None:
            self.ctx.gateway.send_order(
                Order("entry", symbol, "Buy", 1, "Market")
            )

    def on_trade(self, trade):
        pass

    def on_order_update(self, order):
        pass

    def on_fill(self, fill):
        pass

    def on_end(self, ctx):
        pass

result = BacktestRunner(
    BuyAtAsk,
    instruments=instruments,
    market_data_latency=LatencySpec(distribution="constant", value_ns=0),
    order_latency=LatencySpec(distribution="constant", value_ns=0),
).run(events)
print(result.account)
```

Latency presets are in [`configs/latency`](configs/latency). Their values are placeholders and must be replaced with measurements appropriate to the intended deployment.

## Exact portfolio accounting

Instrument metadata is required by `LinearAccount` and by `BacktestRunner` when
no configured account is supplied. An exchange checks that its validator and
account use identical metadata. Tick/lot integers alone do not specify USDT.

```python
from fractions import Fraction
from backtester.core import Fill, LinearAccount, format_usdt

account = LinearAccount("1000", instruments=instruments, maker_bps="-1", taker_bps="10")
account.apply_fill(Fill("entry", "BTCUSDT", "Buy", 201, 2))
account.mark(Fraction(403, 2), symbol="BTCUSDT")
account.apply_funding("0.0001", Fraction(403, 2), symbol="BTCUSDT")
position = account.snapshot("BTCUSDT")
portfolio = account.snapshot()
print(position.average_entry, position.basis)  # exact Fraction values
print(format_usdt(portfolio.equity) if portfolio.equity is not None else "unmarked")
```

`portfolio.positions` contains immutable per-symbol snapshots. `initial_cash`
stays separate from current `cash`; `equity = cash + unrealized_pnl`. Unmarked
open exposure makes unrealized PnL and equity `None`. Flat positions require no
mark. Fills immediately affect valuation at the current mark. Funding records
cash flow at the supplied mark; it does not select a new valuation mark.
Single-symbol accounts also support `account.position`, `account.average_entry`
and omitted `symbol` for mark/funding calls. Multi-symbol callers must select a
symbol; positions in different assets are never added together.

Amounts and average entry remain exact rational values throughout accumulation.
`format_usdt` applies half-even rounding to eight decimals only for display.
Automatic mark selection/staleness, ticker funding and margin/liquidation remain
B04 work. The runner uses `OrderExchange`, the validated lifecycle over `TakerExchange`.
`on_order_update` receives immutable `OrderUpdate` (or `CommandReject` for unknown
IDs). Accepted acknowledgements precede fills and final updates on one ordered
`ack_latency` channel. `gateway.cancel_order(id)`,
`amend_order(id, quantity=total, price=ticks)` and `set_timer(id, absolute_ns)`
use virtual time. Amend replaces the remainder and loses queue priority; failure
preserves the original. Market/IOC cancel unfilled quantities; FOK is atomic.
Limit/PostOnly remainders rest until filled, cancelled or end-of-data.
Timers stop at `end_time_ns` (default last input time); caused commands/feedback
drain afterward. The single-use runner limits processed events with `max_events`.
End-of-data cancellation callbacks and `on_end` cannot submit new commands.
These internal policies do not claim wire compatibility or exchange risk parity.

## Package layout

- `backtester/data`: recorder parsing, normalized events, reader, and local books
- `backtester/core`: queue, latency, matching, fill models, accounting, validation, and exchange path
- `backtester/research`: strategy protocol and in-process runner
- `configs/latency`: placeholder home and colo latency presets
- `tests`: executable behavior checks
- [`plan.md`](plan.md): full implementation and validation plan
- [`../docs/assumptions.md`](../docs/assumptions.md): explicit simulator assumptions

## Suggested commits

Keep the history reviewable by separating changes by responsibility:

1. `backtest: add uv project and pytest setup`
   - `pyproject.toml`, `uv.lock`, `.gitignore`
2. `backtest: add recorder parser and local book reconstruction`
   - `backtester/data/*`, package exports, parser/book tests
3. `backtest: add deterministic simulation core`
   - `backtester/core/events.py`, `latency.py`, `matching.py`, `accounting.py`
4. `backtest: add exchange validation and fill models`
   - `exchange.py`, `validation.py`, `ratelimit.py`, `fillmodels.py`, related tests
5. `backtest: add delayed research runner`
   - `backtester/research/*`, runner and look-ahead tests
6. `docs: document backtester assumptions and latency presets`
   - `configs/latency/*`, `docs/assumptions.md`, `backtest/README.md`

Because these files are currently uncommitted or already grouped in broad commits, use `git add <paths>` for each group and create the commits in dependency order. Do not use `git add .` if you want to preserve those boundaries.
