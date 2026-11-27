from dataclasses import replace
from fractions import Fraction
import json

import pyarrow.parquet as pq
import pytest

from backtester.core import LatencySpec, LinearAccount, Order
from backtester.data.serialization import sha256_file
from backtester.research import BacktestRunner
from backtester.research.reports import (ReportData, SCHEMAS, calculate_metrics, fixed_equity,
                                        write_report)
from test_lifecycle import INST, Strategy, market

PROVENANCE = {'git_commit': 'fixture-commit', 'input_hashes': ['fixture-sha256'], 'parser_version': 'fixture-v1'}
SECOND = 1_000_000_000


class Buy(Strategy):
    def on_book(self, symbol, book):
        if not hasattr(self, 'sent'):
            self.sent = True
            self.ctx.gateway.send_order(Order('buy', symbol, 'Buy', 2, 'Market'))


def run():
    account = LinearAccount('1000', instruments=INST, taker_bps='10')
    return BacktestRunner(Buy, account=account, order_latency=LatencySpec(value_ns=1),
                          end_time_ns=3*SECOND).run([
        market(SECOND), market(2*SECOND, uid=2, bids=((99, 0), (103, 10)), asks=((101, 0), (105, 10)))])


def test_report_artifacts_match_golden_account_and_decision_metrics(tmp_path):
    result = run()
    report = result.report
    manifest = write_report(tmp_path / 'run', report, provenance=PROVENANCE)
    path = tmp_path / 'run'
    for name, digest in manifest['artifacts'].items():
        assert sha256_file(path / name) == digest
    for name, schema in SCHEMAS.items():
        assert pq.read_table(path / f'{name}.parquet').schema == schema
    fills = pq.read_table(path / 'fills.parquet').to_pylist()
    assert fills == [dict(time_ns=SECOND+1, order_id='buy', symbol='X', side='Buy',
                          price=101, quantity=2, liquidity='taker', decision_time_ns=SECOND,
                          decision_mid='100/1', execution_mid='100/1')]
    equity = pq.read_table(path / 'equity.parquet').to_pylist()
    assert [row['time_ns'] for row in equity] == [SECOND, 2*SECOND, 3*SECOND]
    assert [row['equity'] for row in equity] == ['1000/1', '502899/500', '502899/500']
    metrics = json.loads((path / 'metrics.json').read_bytes())
    assert metrics['gross_pnl'] == '6/1'
    assert metrics['net_pnl'] == '2899/500'
    assert metrics['fees'] == '101/500'
    assert metrics['turnover'] == '202/1'
    assert metrics['fill_ratio_by_symbol'] == {'X': '1/1'}
    assert metrics['slippage_bps'] == '100/1'
    assert metrics['adverse_selection_bps']['1']['mean'] is None
    header = json.loads((path / 'header.json').read_bytes())
    assert header['invalid_book_ns'] == {'X': '0'}
    assert header['fill_model'] == 'trade_through'
    assert header['warnings']


def test_two_runs_are_byte_identical_except_observations(tmp_path):
    first, second = run().report, run().report
    write_report(tmp_path / 'a', first, provenance=PROVENANCE, observations={'duration': 1, 'host': 'a'})
    write_report(tmp_path / 'b', second, provenance=PROVENANCE, observations={'duration': 2, 'host': 'b'})
    for file in (tmp_path / 'a').iterdir():
        if file.name != 'observations.json':
            assert file.read_bytes() == (tmp_path / 'b' / file.name).read_bytes(), file.name
    assert (tmp_path / 'a' / 'observations.json').read_bytes() != (tmp_path / 'b' / 'observations.json').read_bytes()
    with pytest.raises(FileExistsError):
        write_report(tmp_path / 'a', first, provenance=PROVENANCE)


def test_runner_independent_writer_with_maker_horizons_and_invalid_coverage(tmp_path):
    report = run().report
    fills = ({**report.fills[0], 'time_ns': SECOND, 'liquidity': 'maker'},)
    mids = ({'time_ns': SECOND, 'symbol': 'X', 'mid': Fraction(100)},
            {'time_ns': 2*SECOND, 'symbol': 'X', 'mid': Fraction(99)},
            {'time_ns': 11*SECOND, 'symbol': 'X', 'mid': None},
            {'time_ns': 61*SECOND, 'symbol': 'X', 'mid': Fraction(102)})
    data = ReportData(report.resolved_config, report.orders, fills, report.equity, mids,
                      {**report.quality, 'end_ns': 61*SECOND, 'observed_end_ns': 61*SECOND}, report.account, report.status)
    samples = fixed_equity(data.equity, SECOND, 3*SECOND)
    metrics = calculate_metrics(data, samples, SECOND)
    assert metrics['adverse_selection_bps'] == {
        '1': {'mean': Fraction(100), 'observations': 1},
        '10': {'mean': None, 'observations': 0},
        '60': {'mean': Fraction(-200), 'observations': 1}}
    write_report(tmp_path / 'engine-fixture', data, provenance=PROVENANCE)


def test_fixed_frequency_metrics_use_no_future_state_and_known_drawdown():
    rows = [dict(time_ns=t, equity=Fraction(e)) for t, e in [(0, 100), (15, 80), (25, 120)]]
    samples = fixed_equity(rows, 10, 30)
    assert [row['equity'] for row in samples] == [100, 100, 80, 120]
    from backtester.research.reports import _risk_metrics
    metrics = _risk_metrics(samples, 10)
    assert metrics['max_drawdown'] == Fraction(1, 5)
    assert metrics['sharpe'] is not None
    assert _risk_metrics([{'equity': None}, {'equity': 100}], 10)['sharpe'] is None
    assert _risk_metrics([{'equity': 100}, {'equity': 100}], 10)['sharpe'] is None
    with pytest.raises(ValueError, match='budget'):
        fixed_equity(rows, 1, 3_000_000)


def test_rejected_commands_empty_tables_and_missing_provenance(tmp_path):
    class Reject(Strategy):
        def on_start(self, ctx):
            super().on_start(ctx)
            ctx.gateway.cancel_order('unknown')
    report = BacktestRunner(Reject, instruments=INST).run([]).report
    assert report.orders[0]['status'] == 'CommandRejected'
    write_report(tmp_path / 'empty', report, provenance=PROVENANCE)
    assert pq.read_table(tmp_path / 'empty' / 'fills.parquet').num_rows == 0
    with pytest.raises(ValueError, match='provenance'):
        write_report(tmp_path / 'bad', report, provenance={})
    assert not (tmp_path / 'bad').exists()


def test_amended_orders_use_midpoint_at_amend_decision():
    class Amend(Strategy):
        def on_book(self, symbol, book):
            if self.ctx.gateway.now() == 10:
                self.ctx.gateway.send_order(Order('o', symbol, 'Buy', 1, 'Limit', 99))
            else:
                self.ctx.gateway.amend_order('o', price=105)
    report = BacktestRunner(Amend, instruments=INST).run([
        market(10), market(20, uid=2, bids=((99, 0), (103, 10)), asks=((101, 0), (105, 10))) ]).report
    assert report.fills[0]['decision_time_ns'] == 20
    assert report.fills[0]['decision_mid'] == 104


def test_epoch_timestamps_sample_only_the_run_window(tmp_path):
    epoch = 1_800_000_000 * SECOND
    report = BacktestRunner(Strategy, instruments=INST, end_time_ns=epoch+2*SECOND).run([market(epoch)]).report
    write_report(tmp_path / 'epoch', report, provenance=PROVENANCE)
    rows = pq.read_table(tmp_path / 'epoch' / 'equity.parquet').to_pylist()
    assert [row['time_ns'] for row in rows] == [epoch, epoch+SECOND, epoch+2*SECOND]


def test_slippage_uses_delayed_strategy_book_and_not_exchange_mid():
    report = BacktestRunner(Buy, account=LinearAccount('1000', instruments=INST),
                            market_data_latency=LatencySpec(value_ns=5),
                            order_latency=LatencySpec(value_ns=2)).run([
        market(10), market(16, uid=2, bids=((99, 0), (103, 10)), asks=((101, 0), (105, 10))) ]).report
    assert report.fills[0]['time_ns'] == 17
    assert report.fills[0]['price'] == 105
    assert report.fills[0]['decision_time_ns'] == 15
    assert report.fills[0]['decision_mid'] == 100


def test_raw_and_cached_fixture_runs_produce_identical_artifacts(tmp_path):
    from backtester.data.cache import prepare_dataset
    from backtester.data.reader import iter_merged_events
    from test_data_pipeline import raw_file
    from test_replay_contract import instruments
    source = raw_file(tmp_path)
    metadata = instruments()
    cached = prepare_dataset([source], metadata, tmp_path / 'cache', initial_session='clip')
    raw = iter_merged_events([source], metadata, initial_session='clip')
    for label, events in [('raw', raw), ('cached', cached)]:
        report = BacktestRunner(Buy, instruments=metadata).run(events).report
        write_report(tmp_path / label, report, provenance=PROVENANCE)
    for file in (tmp_path / 'raw').iterdir():
        assert file.read_bytes() == (tmp_path / 'cached' / file.name).read_bytes()


def test_report_can_publish_after_rejecting_oversized_order(tmp_path):
    class Oversized(Strategy):
        def on_book(self, symbol, book):
            self.ctx.gateway.send_order(Order("oversized", symbol, "Buy", 2**63, "Market"))

    result = BacktestRunner(Oversized, instruments=INST).run([market()])
    reject, = result.order_updates
    assert not reject.accepted and reject.ret_code == 10001
    write_report(tmp_path / "run", result.report, provenance=PROVENANCE)
    row, = pq.read_table(tmp_path / "run" / "orders.parquet").to_pylist()
    assert (row["order_id"], row["status"], row["reason"]) == (
        "oversized", "Rejected", reject.reason,
    )
    assert row["quantity"] is None and row["remaining"] is None
    assert json.loads(row["rejected_values"]) == {"quantity": str(2**63), "remaining": str(2**63)}


def test_maker_adverse_selection_uses_book_visible_at_exchange_execution():
    from test_simulation_models import Maker, trade

    result = BacktestRunner(Maker, instruments=INST).run([
        market(SECOND), trade(2*SECOND, 1, price=98),
        market(2*SECOND, uid=2, bids=((99, 0), (97, 10)), asks=((101, 0), (99, 10))),
        trade(3*SECOND, 1, side="Buy", price=99),
    ])
    assert len(result.fills) == 1
    samples = fixed_equity(result.report.equity, SECOND, 3*SECOND)
    metrics = calculate_metrics(result.report, samples, SECOND)
    # The trade fills at mid 100. The subsequent book moves the mid to 98.
    assert metrics["adverse_selection_bps"]["1"] == {"mean": 200, "observations": 1}

    legacy_fill = result.report.fills[0].copy()
    del legacy_fill["execution_mid"]
    legacy = replace(result.report, fills=(legacy_fill,))
    assert calculate_metrics(legacy, samples, SECOND)["adverse_selection_bps"]["1"]["observations"] == 0


def test_failed_parquet_write_leaves_destination_available_for_retry(tmp_path, monkeypatch):
    report = run().report
    destination = tmp_path / "run"
    write_table = pq.write_table

    def fail_on_fills(table, path, **options):
        if path.name == "fills.parquet":
            raise OSError("simulated disk full")
        write_table(table, path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(pq, "write_table", fail_on_fills)
        with pytest.raises(OSError, match="simulated disk full"):
            write_report(destination, report, provenance=PROVENANCE)
    assert list(tmp_path.iterdir()) == []
    manifest = write_report(destination, report, provenance=PROVENANCE)
    assert sha256_file(destination / "fills.parquet") == manifest["artifacts"]["fills.parquet"]
