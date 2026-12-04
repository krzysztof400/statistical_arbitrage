# Statistical Arbitrage Engine

Start with the [repository wiki](docs/README.md) for implementation status,
the ordered roadmap, planning decisions and model handoff instructions.

## Native C++ setup

On 64-bit Linux, install CMake 3.28+, a C++20 compiler, Ninja, Git, Python
3.10+, pkg-config, GMP C++ and JsonCpp development headers. On Ubuntu the
library packages are `libgmp-dev` and `libjsoncpp-dev`. From the repository root run

```sh
cmake -S engine -B build/engine -G Ninja -DCMAKE_BUILD_TYPE=Debug
cmake --build build/engine --parallel 2
ctest --test-dir build/engine -L correctness --output-on-failure
./build/engine/src/bot
./build/engine/src/bot --threaded --config engine/config/paper.json
./build/engine/src/bot --build-info
```

The paper fixture buys one AAAUSDT lot at 201 ticks. Both execution modes use the
same strategy, book, risk and order handlers. The default run reports one fill,
cash of `99.99989950` and midpoint equity of `99.99964950` USDT. Pair metadata,
fixture order, limits, fees and snapshot times come from the startup JSON.
The threaded mode accepts an optional integer `worker_cpu` in that file.

CTest exercises the shared v1 replay and accounting vectors, paper execution,
recovery and concurrent queues. Test builds fetch Catch2 v3.7.0 on first
configuration. To use a local checkout add
`-DFETCHCONTENT_SOURCE_DIR_CATCH2=/absolute/path/to/Catch2`. Configure separate
build directories with `-DARB_COMPILER_PROFILE=debug|sanitize|tsan|release|benchmark`.
Release and benchmark executables target the build host's CPU.

### Execution and recovery

The paper mock fills a price-capped IOC order against available top-of-book lots
and cancels the remainder. Both books must be valid and fresh. The execution
owner reserves outstanding buy and sell exposure before dispatch and retains
reservations through partial fills, cancellation and uncertain outcomes.
It checks scaled instrument limits, position and aggregate notional, fees,
leverage, marked loss from starting capital, request rate and reduce-only lots.

`--checkpoint PATH` enables single-writer, atomically replaced and fsynced
account snapshots. Each accepted command is durable before transport dispatch.
Startup and reconnect require an authoritative snapshot covering the last command
sequence, all local order IDs, cumulative executions, positions, cost basis
and cash. Missing outcomes leave admission closed. The sample mock starts with
an empty remote account, so pointing it at a previously traded checkpoint
reports a reconciliation mismatch. The engine library accepts the full remote
snapshot and missing attributed executions for recovery.

The threaded runtime has one ingress producer and one owner of strategy,
execution and account state. Full ingress rejects the unpublished event, latches
the fault and drains admitted feedback. Normal end-of-input drains accepted work.
Operator shutdown suppresses queued commands, joins the worker and reports
outstanding orders. The fixed-pair strategy runs in fresh paper sessions and in
deterministic simulator replay. The backtester instructions cover startup
parameters, recovery and run artifacts. [Replay the C++ engine](backtest/README.md#replay-the-c-engine)

### Read-only Bybit testnet probe

Install libcurl 7.85+ and OpenSSL development headers (`libcurl4-openssl-dev`
and `libssl-dev` on Ubuntu), then run from the repository root.

```sh
cmake -S engine -B build/bybit -G Ninja -DARB_ENABLE_BYBIT_TESTNET=ON
cmake --build build/bybit --parallel 2
ctest --test-dir build/bybit -L bybit --output-on-failure
./build/bybit/bybit/bybit_testnet BTCUSDT
```

The probe queries instrument metadata and a public REST order-book snapshot on
testnet. It prints the matching-engine timestamp in nanoseconds, best bid and ask
in integer ticks and lots, and instrument steps as exact rational numbers. The
CTest suite runs offline.

For the public depth-50 WebSocket probe, use libcurl 8.15+ with `wss` support
and run `./build/bybit/bybit/bybit_testnet BTCUSDT --stream`. It reports the
latest valid book after the subscription and first heartbeat are confirmed,
typically after 20 seconds. On failure it tries up to three connections, each
with a fresh snapshot. The JSON field `websocket_attempts` shows how many
connections were needed. [Bybit public WebSocket](https://bybit-exchange.github.io/docs/v5/ws/connect)

To check signed access to a unified wallet, supply a read-only testnet key via
`BYBIT_TESTNET_API_KEY` and `BYBIT_TESTNET_API_SECRET` and append `--wallet`.
Use a synchronized system clock. This reports whether the wallet request
succeeded. [Bybit V5 authentication](https://bybit-exchange.github.io/docs/v5/guide)

To check private WebSocket access, use the same testnet credentials and run
`./build/bybit/bybit/bybit_testnet --private-stream`. The probe confirms
authentication, subscriptions to linear orders, executions, positions and wallet
updates, and the first heartbeat reply. It reports row counts by topic from the
successful connection. Zero rows are valid on an idle account.
[Bybit V5 WebSocket authentication](https://bybit-exchange.github.io/docs/v5/ws/connect)

### Bybit order command transport

The optional Bybit build provides `arb::bybit::OrderTransport` for engine
sessions. It sends signed testnet REST requests for one-way linear limit IOC
orders, amendments and cancellations. Prices and quantities use the instrument's
exact tick and lot sizes. A successful response leaves the command pending for
private feedback. A lost or ambiguous reply moves the session into reconciliation.
Symbol-scoped cancel-all also requires reconciliation.

Run `ctest --test-dir build/bybit -R bybit_order_contracts --output-on-failure`
to exercise the command path with offline responses. The probe CLI is read-only.
[Bybit order API](https://bybit-exchange.github.io/docs/v5/order/create-order)

### Queue benchmark

Measure a compiled variant after its ThreadSanitizer and native FIFO, wraparound,
concurrency and shutdown checks have passed. From the repository root run

```sh
python3 engine/bench/run_variant.py spsc --build-root build/variants --output build/results
```

Choose `spsc`, `legacy_spsc` or `mutex`. The optimized ring defaults to
acquire/release ordering, 64-byte alignment, cached indices, mask indexing,
pause wait, capacity 4096 and 64-byte messages. Use `--define ARB_MEMORY_ORDER=seq_cst`
or another supported compile-time option for a separate build. The baseline
ring is identified by source SHA-256
`017fbb0f190b64248ec9e2543e5ca3256d668719928474ae2f0cb0060b0a1e81`.
The mutex queue provides the same bounded FIFO and close/drain semantics.
Each invocation archives verification logs, raw latency samples, histogram,
percentiles, throughput, full/empty attempts, CPU placement and build identity.
Use `--producer-cpu`, `--consumer-cpu`, `--messages` and `--warmup` for the
closed-loop workload. The runner also accepts `--catch2-source` for offline builds.

For CTest orchestration configure a benchmark build with
`-DARB_ENABLE_PERF_TESTS=ON`, build it, then run
`ctest --test-dir <build-dir> -L performance -j 1 --output-on-failure`.
This runs the native queue correctness prerequisite and writes a new result
directory under `<build-dir>/measurements/` on each invocation.

## Python backtester setup

Install Python 3.11+ and `uv`. From the repository root:

```sh
cd backtest
uv sync --locked --dev
uv run --locked pytest -q
```

`uv sync` creates `.venv`, installs the editable backtester and the dev dependencies
from `uv.lock`. The implemented backtester has no third-party runtime dependencies.
After setup, `./.venv/bin/python -m pytest -q` runs without syncing or network access.
System Python need not have pytest. To check a fresh environment without replacing
an existing one, use `UV_PROJECT_ENVIRONMENT=/tmp/stat-arb-backtest-clean` with both
uv commands (choose an unused path).

See [backtester usage](backtest/README.md) and [shared contracts](docs/contracts.md).
The recorder has a separate Python 3.13+ environment and lockfile; see its
[README](misc/datarecorder/README.md). Its WebSocket dependency is not required
for offline tests. The C++ image includes Python for build metadata. Install uv separately for the backtester.

## Docker and VS Code

Build the C++ development image from the repository root:

```sh
docker build -f engine/Dockerfile -t statistical-arbitrage-dev engine
docker run --rm -it -v "$PWD:/app" -w /app statistical-arbitrage-dev
```

Inside the shell, run the native commands above. For matching file ownership,
add `--build-arg UID="$(id -u)" --build-arg GID="$(id -g)"` to `docker build`.
The Ubuntu 24.04 image installs tools from apt without version pins.

The existing Dev Container configuration is
[`engine/.devcontainer/devcontainer.json`](engine/.devcontainer/devcontainer.json).
Open **engine/** as the VS Code workspace, then select **Dev Containers: Reopen
in Container**. In that workspace run:

```sh
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Debug
cmake --build build
ctest --test-dir build --output-on-failure
```

The configuration mounts the host's `~/.bashrc` and a ccache volume; it does not
configure a compiler cache launcher. There is no root Dev Container configuration.

Verified tool/dependency versions, clean setup results and untested paths are
recorded in [the setup baseline](docs/setup-baseline.md).
