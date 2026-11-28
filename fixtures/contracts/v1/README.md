# Shared contract fixtures v1

These are synthetic, hand-specified golden vectors for
[`docs/contracts.md`](../../../docs/contracts.md), shared by the Python and C++ runtimes. No credentials, recorded personal data or current exchange limits
are used. Files are ordinary UTF-8 JSON; load numbers exactly.

| File | Required top-level fields and meaning |
|---|---|
| `instruments.json` | `schema_version`, `venue`, `category`, `instruments`: exact symbol, base/quote/settlement currency and decimal tick/lot strings |
| `replay.json` | `schema_version`, `stream_id`, ordered `sessions` and `files`, `records`, `expected_events`, `expected_duplicate_count`, `expected_book_checks` |
| `rejections.json` | `schema_version`, `cases`: each has `name`, `records`, `expected_error`, `expected_source` |
| `accounting.json` | `schema_version`, `currency`, `initial_cash`, `maker_bps`, `taker_bps`, ordered `actions`, exact expected notionals/checkpoints/positions/totals, display/fee/rounding cases |

A recorder `record` contains logical `source=[file_order,line_no]`, `session_order`,
string `recv_ns`, and the raw wire object `message`. **Raw wire JSON preserves
its original numeric types**, unlike normalized int64 strings. Serialize a raw
record as `<recv_ns>\t<JSON(message)>\n` when constructing gzip input for B01.
`stored_at` optionally identifies the physical location of an overlapping copy;
its explicit manifest mapping preserves the original logical `source`. Without
that mapping, physical and logical coordinates are identical. The rejection
vectors start in an explicitly assigned clipped session `s0`, with invalid books.

An expected event has exactly `source=[file_order,line_no,item_index]`,
`session_order`, `session_id`, `recv_ns`, `time_ns`, `time_source`, `kind`, `payload`.
Marker payloads are null. Book payloads contain `symbol`, `topic`, `update_id`,
`sequence`, `reset_epoch`, `is_snapshot`, `bids`, `asks`. Trade payloads contain
`symbol`, `trade_id`, `trade_time_ns`, `side`, `price`, `quantity`.
Times/IDs/ticks/lots are decimal strings; coordinates and reset epochs are small
JSON integers. Array order is significant. Unknown versions or missing fields fail.

`expected_book_checks` are observations after the zero-based event index; best
bid/ask refer to **executable** state and must be null when invalid. The replay
covers mixed-topic arrival order, two trades in a batch, equal-time trade-first
ordering, overlap, a nonconsecutive update ID, `u=1` reset, a crossed book,
disconnect/reconnect at the same timestamp, ignored pre-snapshot delta and reused
trade/book IDs in a new session. Marker times differ deliberately from receive
times; all market timestamps are large enough to expose float precision hazards.

Accounting actions execute in array order. Fill prices/quantities are ticks/lots;
mark/funding mark values are rational ticks. All expected monetary, basis and
average-entry values are reduced `n/d` strings. `after_action` is zero-based.
Checkpoints include null equity for unmarked exposure. `expected_positions` and
`expected_totals` describe the final portfolio. `fee_cases` and `rounding_cases`
are independent calculations, not additional actions on the portfolio.

Hand calculation: AAA buys one lot at 200 and two at 201 with scale 0.0005,
so basis is 0.301 USDT and average entry is 602/3 ticks. Selling one lot at 202
releases 301/3000 USDT of basis and realizes 1/1500 USDT. Selling three at 198
closes the two remaining lots and opens one short; cumulative realized PnL is
-0.002, remaining basis 0.099. The BBB position uses scale 0.025. Final unrealized
PnL is 0.201, fees 0.002699 and funding cash flow -0.02102 USDT, giving equity
100.175281 from initial cash 100. Fees include both sides of the reversal.

From `backtest/`, run:

```sh
./.venv/bin/python -m pytest tests/test_contract_fixtures.py -q
```

These tests check fixture types, source references, times/scales, total ordering
and independent accounting identities. Run the complete Python suite for actual
runtime conformance as well:

```sh
./.venv/bin/python -m pytest -q
```

`test_replay_contract.py` builds gzip inputs with explicit overlap/session mappings
and compares all normalized fields, book observations and rejection codes through
the production reader/parser/books. `test_accounting_contract.py` executes every
action through the portfolio and compares exact checkpoint/position/totals, fees
and display rounding. After building the C++ engine, run the same golden vectors
through its normalizer, books and portfolio with
`ctest --test-dir build/engine -R engine_contracts --output-on-failure` from the repository root.
