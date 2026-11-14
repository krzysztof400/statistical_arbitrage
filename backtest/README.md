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
- Linear position, PnL, funding, and maker/taker fee accounting
- Instrument validation, token-bucket rate limits, and an integrated taker exchange
- Minimal delayed-book in-process research runner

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
against shared golden fixtures. B02 accounting conformance is the next gate. Package discovery includes only `backtester*`.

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
snapshot. The research runner delivers immutable invalidations and resets shadow
consumption on snapshots; per-level shadow resets remain B03 work.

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
    market_data_latency=LatencySpec(distribution="constant", value_ns=0),
    order_latency=LatencySpec(distribution="constant", value_ns=0),
).run(events)
print(result.account)
```

Latency presets are in [`configs/latency`](configs/latency). Their values are placeholders and must be replaced with measurements appropriate to the intended deployment.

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
