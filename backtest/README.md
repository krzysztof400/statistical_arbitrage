# Statistical Arbitrage Backtester

Deterministic Python primitives for replaying Bybit USDT linear-perpetual order-book data and testing research strategies.

The target time/scale/ordering rules and shared fixtures are defined in
[`../docs/contracts.md`](../docs/contracts.md). The current parser still copies
exchange milliseconds without conversion and uses receive time for markers;
B01 will bring it into conformance. See [known gaps](../docs/status.md).

## Status

Implemented:

- JSONL.gz recorder parsing, including concatenated gzip members
- Integer tick and lot normalization from instrument metadata
- Snapshot/delta book reconstruction with gap invalidation and crossed-book diagnostics
- Deterministic k-way event merging and overlap deduplication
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
The suite covers current primitives and shared-fixture consistency; it does not
yet establish B01/B02 conformance. Package discovery includes only `backtester*`.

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

for event in iter_events("data/raw/bybit_linear_20261012_10.jsonl.gz", instruments):
    print(event.time_ns, event.kind)

for event in iter_merged_events(paths, instruments):
    process(event)
```

The current implementation requires `u == previous_u + 1`. This is an existing
limitation, not a verified exchange guarantee; B01 must implement the continuity
policy in the shared contract. After invalidation, a fresh snapshot is required.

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
