# Statistical Arbitrage Engine

Start with the [repository wiki](docs/README.md) for implementation status,
the ordered roadmap, planning decisions and model handoff instructions.

## Native C++ setup

Install CMake 3.28+, a C++20 compiler, Ninja and Git. Run from the repository root:

```sh
cmake -S engine -B build/engine -G Ninja -DCMAKE_BUILD_TYPE=Debug
cmake --build build/engine --parallel 2
ctest --test-dir build/engine --output-on-failure
./build/engine/src/bot
```

CMake fetches Catch2 **v3.7.0** from GitHub on first configuration; network access
is required. To use an already downloaded copy of that version, add
`-DFETCHCONTENT_SOURCE_DIR_CATCH2=/absolute/path/to/Catch2` when configuring.
An installed Catch2 package alone does not bypass the current FetchContent setup.
The example engine prints `It works: 42` and exits. CTest currently runs one mock
strategy test executable; it is not a trading-engine integration suite.

For a clean build, choose a new directory (for example `build/engine-clean`) in
all three CMake/CTest commands. Do not reuse a cache made with a different source
path or compiler. Rebuild after source changes. For Release use a separate
`build/engine-release` directory and `-DCMAKE_BUILD_TYPE=Release`; the library
currently uses `-O3 -march=native -flto`, so its binary is host-specific.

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
for offline tests. Python tooling is not installed by the C++ Docker image.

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
