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
- Integrated optimistic, trade-through, and queue maker fills with price/arrival allocation
- Exact per-symbol scaled USDT positions, rational cost basis, PnL, funding and fees
- Ticker schema v2, automatic fresh marks, configured funding schedules and optional margin/liquidation
- Instrument validation, token-bucket rate limits, and an integrated taker exchange
- Validated delayed research runner with immutable order states, ack/fill latency,
  timers, cancel/amend, resting remainders and end-of-data cancellation

Actual-engine fixed-pair and fixture replays, parameter sweeps and a stepped REST/WebSocket fixture are available below. Walk-forward fitting is deferred. Margin uses a simplified configured model.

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
and B02 exact accounting against shared golden fixtures, plus B03 lifecycle and B04 maker/valuation/risk fixtures. Package discovery includes only `backtester*`.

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
all input before sorting. Preprocessing rejects inputs exceeding its explicit
record, event, uncompressed-byte or line budgets; it does not spill sorts to disk.
Defaults are 1 million records, 2 million events, 256 MB of message bytes and
8 MB per line. These are input budgets, not a process RSS guarantee; Python book
and deduplication objects add overhead. Raise limits deliberately for larger data.

### Metadata, cache and quality (D01)

Fetch a paginated instrument snapshot explicitly (never during replay):

```bash
python -m backtester.data.instruments instruments.json
```

Snapshots retain raw responses, endpoint, retrieval time and payload SHA-256.
`load_snapshot(json.load(...))` verifies the payload and selects USDT linear
perpetuals. The core currently has one quantity cap, so the adapter conservatively
uses the smaller market/limit maximum; original limits remain in the snapshot.
Fields follow the [official instrument endpoint](https://bybit-exchange.github.io/docs/v5/market/instrument).

```python
from backtester.data.cache import prepare_dataset

dataset = prepare_dataset(paths, instruments, "data/cache", initial_session="clip",
                          schema_version=2, metadata_provenance={"snapshot_sha256": "..."})
events = iter(dataset)  # reusable, 4096-event Parquet batches; no raw JSON parsing
print(dataset.quality, dataset.manifest)
```

Cache identity includes ordered input hashes, metadata and provenance, parser/cache
versions, Arrow version and replay options (including session/overlap mappings).
Only fully validated datasets publish atomically; checksums reject damaged caches.
Parquet has typed event/time/source columns and a canonical JSON payload column,
including exact rational ticker fields. Quality covers the first-to-last exchange
time, per-symbol book/trade/ticker counts, invalid duration, crossings and reasoned
gaps; `data_quality(..., end_time_ns=...)` includes an explicit invalid tail.
An absent topic is reported as zero observations, never inferred to be complete.
Cache retention is manual: delete unused content-addressed directories when no
reader is using them. No automatic eviction occurs.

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
The runner uses `OrderExchange`, the validated lifecycle over `TakerExchange`.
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

## Maker, valuation and margin policies

`BacktestRunner(fill_model="trade_through")` defaults to strict trade-through.
`optimistic` fills full resting size when the opposite best reaches the limit.
`queue` initializes external queue ahead from visible size times exact
`queue_pessimism` (default 1). Opposite-aggressor trade volume first depletes queue,
then excess fills in the same print. Own orders share print volume once, in price
and arrival order. Amending loses arrival priority. Fractional queue estimates
are exact; sub-lot executable excess is discarded conservatively per print.

Queue cancellation rules are `behind_us` (default), `ahead_of_us`, or
`proportional` (deterministic floored proportional attribution). Reductions subtract
prints observed since the prior level update before attributing cancellations.
Snapshots rebuild queue estimates. All models block fills against invalid books.

```python
from backtester.core import FundingConfig, MarginConfig, MarkPolicy

# Pass schema_version=2 to iter_events/iter_merged_events/parse_record to enable
# ticker events; v1 remains the default and ignores tickers.
events = iter_merged_events(paths, instruments, initial_session="clipped-0", schema_version=2)
runner = BacktestRunner(
    BuyAtAsk, account=account,
    fill_model="queue", queue_pessimism="1.25", cancellation_rule="behind_us",
    mark_policy=MarkPolicy(max_age_ns=60_000_000_000, fallback_to_mid=True),
    funding=FundingConfig(mode="ticker"),
    margin=MarginConfig(leverage="5", maintenance_rate="0.005"),
)
result = runner.run(events)
print(result.status, result.warnings, result.funding_payments)
```

These numbers illustrate simulator settings, not exchange limits or recommendations.
Ticker schema v2 uses message `ts` milliseconds converted to ns; same-time ordering
is trade, book, ticker, disconnect. Ticker mark ticks can be rational. Snapshot
clears ticker fields; missing delta fields retain their values and last explicit
field timestamps. Disconnect clears ticker state. Freshness is inclusive through
`max_age_ns` (default 60 seconds, a simulator choice); expiry also runs without
new market input. Prefer fresh ticker mark, then fresh valid book midpoint if
configured, then `None`. Unmarked exposure leaves equity unavailable.

Funding modes: `ignore` (default, warning), `ticker` (recorded `nextFundingTime`,
latest rate and fresh ticker mark/rate), or `constant` (explicit decimal
`constant_rate` and `times_ns={symbol: (absolute_ns, ...)}`). Constant funding uses
the selected fresh mark. No schedule is inferred. Stale/missing funding sources
skip payment with a warning; duplicate times pay once and changed future schedules
are fenced. Inspect `result.warnings` for missing coverage or excluded funding.
See official [ticker fields](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker).

Margin is disabled unless `MarginConfig` is supplied. The simplified cross-
portfolio check uses exact marked gross exposure / leverage plus resting-order,
fee and adverse execution-price reserves. Market orders reserve at the worst
recorded opposite level. Closing exposure is permitted; missing valuation blocks
new risk. Maker fills and amendments recheck funds. Strict equity < gross marked
notional * maintenance_rate stops at `LIQUIDATED`, cancels live orders and drains
feedback while preserving the breach valuation. No forced liquidation fills,
liquidation fees, exchange risk tiers or exchange market-order slippage caps are
modeled. The selected fill model, funding mode, warnings and payments are retained
in `RunResult` and persistent report headers/artifacts.

## Deterministic reports (R01)

```python
from backtester.research import BacktestRunner, write_report

result = BacktestRunner(BuyAtAsk, instruments=instruments,
                        strategy_parameters={}).run(dataset)
write_report("runs/fixture-001", result.report,
             provenance={"git_commit": "<source commit>",
                         "input_hashes": dataset.manifest["inputs"],
                         "parser_version": dataset.manifest["parser_version"],
                         "cache_key": dataset.manifest["key"], "source_dirty": False},
             equity_interval_ns=1_000_000_000,
             observations={"host": "optional host", "duration_seconds": 0})
```

The writer creates a new directory atomically and refuses existing destinations.
Supply actual source provenance, including dirty-source hashes when relevant.
`strategy_parameters` records startup parameters; the strategy factory remains
responsible for applying them. Empirical latency samples are captured in resolved
config, with filesystem paths removed. The initial account, exact instrument/fee
settings, seed, latency distributions, queue/funding/mark/margin policies, rate
bucket startup state, event budget and end time are also recorded.

Version 2 artifacts:

| File | Contents |
| --- | --- |
| `config.resolved.yaml` | Canonical JSON (a YAML subset) of resolved startup settings |
| `manifest.json` | Source/input provenance, seed, serializer versions and SHA-256 of every canonical artifact |
| `orders.parquet` | Exchange-time lifecycle updates and rejected commands, including original order fields, status, action, cumulative filled/remainder and reason/code |
| `fills.parquet` | Exchange execution time and midpoint, order/symbol/side, integer price/lots, maker/taker, decision time and strategy-visible midpoint |
| `equity.parquet` | Fixed-frequency cash/equity, realized/unrealized PnL, fees and funding |
| `book_gaps.parquet`, `quality.json` | Invalidations with time/reason/IDs and coverage, invalid durations and crossings |
| `mids.parquet` | Exchange book midpoints and explicit invalidations for adverse-selection calculations |
| `metrics.json` | PnL, fees, funding, turnover, fill ratios, slippage, sampled Sharpe/drawdown and maker adverse selection |
| `account.json`, `funding.json` | Exact final portfolio and timed funding payments |
| `header.json` | Fill model, resolved latency/funding settings, invalid time, crossed-book count and coverage warnings |
| `observations.json` | Optional host/duration/location observations, excluded from canonical checksums |

Parquet schemas are declared in `research/reports.py`; even empty tables retain
their types. Times/prices/lots are signed int64, amounts/midpoints are reduced
`numerator/denominator` strings, unavailable values are null. Rows preserve causal
order, including equal-time updates. For rejected orders, quantity, price and
remaining values that cannot be represented as signed integers are stored as
strings in the `rejected_values` JSON column. Their integer columns contain null.
Parquet serialization uses pinned PyArrow,
uncompressed pages, fixed row groups and no dictionaries/statistics. Canonical
JSON uses sorted keys and compact UTF-8 with one trailing newline. Reproducibility
requires the same source, Python/Arrow versions, input, config and seed. Host
timing is never a canonical field.

Metrics definitions:

- Gross PnL is the change in realized plus marked unrealized PnL from startup;
  net subtracts run fees and adds run funding. Missing required marks yield null.
  Turnover sums absolute executed notional using both instrument scales.
- Fill ratios use executed lots / latest accepted total quantity per order,
  aggregated per symbol. Rejected creates are excluded; amendments replace the
  denominator. Lots from different symbols are never added into one ratio.
- Slippage is signed execution cost versus the midpoint visible to the strategy
  at the accepted create/amend decision, weighted by reference notional, in bps.
  Missing decision books are excluded; covered reference notional is reported.
- Equity samples start at the first input exchange time and continue every
  configured interval through the configured end or final drained event,
  whichever is later. They use the last state at or before the sample (including
  all equal-time events). No partial final interval is appended. Empty runs start
  at zero. Sample budgets reject accidentally huge grids for epoch timestamps.
- Sharpe uses arithmetic equity returns, sample variance and a 365-day year,
  with Decimal precision 34. Fewer than two returns or zero variance yield null.
  Drawdown is maximum peak-to-trough fractional loss on these same samples.
  Missing/nonpositive sampled equity makes both risk metrics unavailable.
- Maker adverse selection at 1/10/60 seconds is the signed adverse exchange-mid
  move relative to the recorded execution midpoint in bps, weighted by filled lots.
  For legacy adapter rows without that midpoint, the writer can use an earlier
  book. A book at the same timestamp leaves execution order ambiguous, so the
  writer excludes that observation.
  Midpoints carry forward until invalidated. Horizons beyond observed market
  coverage or with invalid/missing endpoint books are excluded, with counts.
  An extended configured end time does not create observed future coverage.

`ReportData` is the runner-independent boundary: an engine adapter can supply the
same timed orders/fills/equity/midpoint rows, quality, final account and resolved
config to `write_report`. Current tests demonstrate fixture/core reporting and
raw/cache equality; actual C++ engine replay and parity remain S00/S01 work.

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

## Replay the C++ engine

Build `bot` using the root README instructions, then run from the repository root.
Set the pair, scales, startup risk limits, and fixture order in
[`configs/engine-replay.json`](configs/engine-replay.json). Pass recording paths in
acquisition order. Only the configured pair is retained from multi-symbol recordings.
Supply `--initial-session clipped` for a recording that starts
inside an existing session.

```sh
backtest/.venv/bin/python -m backtester.research.engine_replay \
  --engine build/engine/src/bot --config backtest/configs/engine-replay.json \
  --output /tmp/arb-engine-run /path/to/recording.jsonl.gz
```

The Python simulator schedules delivery, commands, and private feedback. The C++
process applies book snapshots and deltas, runs the configured strategy, checks risk
and applies exchange feedback. A barrier and per-channel sequence acknowledgements
fence each interaction. The runner compares final order states, fill count, cash,
positions, cost bases and fees exactly. Open positions use the simulator's
exchange-time valuation in the performance report. The output also contains
`engine.json` with the engine's exact state and local valuation, decisions, startup
config, executable hash and compiled build identity. The fixture strategy validates
replay and execution. Its output is fixture PnL.

Use `--matrix matrix.json` to replay the same timeline into a new subdirectory for
each case. Cases can override `fixture_order`, `seed`, `fill_model`,
`market_data_latency_ns`, `order_latency_ns`, `ack_latency_ns`, and `processing_ns`.

```json
[
  {"name": "baseline"},
  {"name": "virtual-load", "processing_ns": 200000, "order_latency_ns": 300000}
]
```

`processing_ns` models the service time of each item on one virtual FIFO worker.
Public deliveries, private feedback and timers wait behind earlier work. The
strategy sees each item at completion. Exchange time continues independently. This
models virtual queueing with a fixed service time. Measured load traces are handled
by the later experiment milestone.

### Fixed-pair strategy

Use [the fixed-pair example config](configs/fixed-pair-replay.json) with the same
command. Set the ordered symbols and instrument metadata for the recording,
then supply the hedge ratio, spread center, thresholds, size, warmup, freshness,
decision interval and unwind timeout. The example uses synthetic instruments.
Each run keeps its startup parameters fixed. Matrix cases can override the
`fixed_pair` object for independent runs.

The engine computes `mid(A) - hedge_ratio * mid(B) - center` in USDT per contract
unit from both fresh book midpoints. A spread at or below the negative entry
threshold buys A and sells B. A spread at or above the positive entry threshold
sells A and buys B. The engine converts A lots to contract quantity, multiplies
by the hedge ratio and rounds down to whole B lots. Each leg uses a price-capped
IOC order. A long spread exits at or above the negative exit threshold and a
short spread exits at or below the positive exit threshold. Both use reduce-only
IOC orders. An incomplete
entry or exit disables new entries and triggers bounded attempts to flatten the
remaining positions. After the last market timestamp, replay drains pending
commands and feedback. Open positions retain their exchange-time valuation.

Reports label these runs `fixed_pair_strategy` and label plumbing runs
`execution_fixture`. The report samples equity from the first completed warmup
and records the strategy phase, incomplete batches, unwind attempts and final
marked exposure. Warmup can finish only while both books remain valid and fresh.
An unfinished warmup produces an empty equity sample series.

### REST and WebSocket fixture

The same simulator core can serve a local, manually stepped Bybit linear fixture.

```sh
backtest/.venv/bin/python -m backtester.server.replay \
  --config backtest/configs/engine-replay.json /path/to/recording.jsonl.gz
```

Connect to `127.0.0.1:8765` and subscribe on `/v5/public/linear` and
`/v5/private`. The latter accepts dummy auth and carries order, execution,
position and wallet updates. The HTTP subset includes create, amend, cancel,
cancel-all, order lookup, position list, wallet balance, instrument info and
orderbook snapshots. Call `POST /replay/step` to apply the next normalized
market event. A recorded public frame is forwarded verbatim after its last
retained normalized event is applied. Order commands use the virtual time of the
most recent step. One final step cancels resting remainders and reports completion.
Use the subprocess command above for fenced engine results independent of host
scheduling.

Wire field shapes follow the documented linear subset. The fixture uses a single
unified USDT account and synthetic order and execution IDs. See the [Bybit trade
API](https://bybit-exchange.github.io/docs/v5/order/create-order) and [WebSocket
API](https://bybit-exchange.github.io/docs/v5/ws/connect).
