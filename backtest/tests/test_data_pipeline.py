from dataclasses import replace
from fractions import Fraction
import gzip
import hashlib
import json

import pytest

from backtester.data.cache import prepare_dataset
from backtester.data.instruments import fetch_snapshot, load_snapshot
from backtester.data.models import NormalizedEvent, Ticker
from backtester.data.quality import data_quality
from backtester.data.reader import iter_merged_events, normalize_records
from backtester.data.serialization import canonical
from test_replay_contract import book_record, instruments
from test_lifecycle import INST, market


def raw_file(tmp_path):
    path = tmp_path / 'raw.gz'
    first = book_record()
    with gzip.open(path, 'wt') as out:
        out.write('100\t' + first.message + '\n')
        out.write('101\t' + first.message + '\n')
        out.write('102\t{"op":"pong"}\n')
    return path


def test_cached_and_raw_replay_agree_and_hit_skips_parser(tmp_path, monkeypatch):
    path = raw_file(tmp_path)
    args = ([path], instruments(), tmp_path / 'cache')
    dataset = prepare_dataset(*args, initial_session='clip')
    assert list(dataset) == list(iter_merged_events([path], instruments(), initial_session='clip'))
    assert dataset.manifest['diagnostics']['duplicates'] == 1
    assert dataset.manifest['diagnostics']['ignored'] == {'pong': 1}
    import backtester.data.cache as module
    monkeypatch.setattr(module, 'iter_merged_events', lambda *a, **k: pytest.fail('parsed cache hit'))
    assert list(prepare_dataset(*args, initial_session='clip')) == list(dataset)


def test_cache_identity_includes_input_metadata_versions_and_options(tmp_path, monkeypatch):
    path = raw_file(tmp_path)
    def prepare(inst=None, **kw):
        return prepare_dataset([path], inst or instruments(), tmp_path / 'cache', initial_session='clip', **kw).directory
    base = prepare()
    assert prepare(schema_version=2) != base
    assert prepare(metadata_provenance={'sha256': 'different'}) != base
    changed = instruments()
    changed['AAAUSDT'] = replace(changed['AAAUSDT'], min_qty=changed['AAAUSDT'].qty_step)
    assert prepare(changed) != base
    import backtester.data.cache as module
    monkeypatch.setattr(module, 'PARSER_VERSION', 'next')
    assert prepare() != base
    with gzip.open(path, 'at') as out:
        out.write('103\t{"op":"pong"}\n')
    assert prepare() != base


def test_failed_validation_never_publishes_cache_and_corruption_fails(tmp_path):
    path = raw_file(tmp_path)
    root = tmp_path / 'cache'
    with pytest.raises(ValueError, match='limit'):
        prepare_dataset([path], instruments(), root, initial_session='clip', max_records=1)
    assert list(root.iterdir()) == []
    dataset = prepare_dataset([path], instruments(), root, initial_session='clip')
    (dataset.directory / 'events.parquet').write_bytes(b'corrupt')
    with pytest.raises(ValueError, match='checksum'):
        prepare_dataset([path], instruments(), root, initial_session='clip')


def test_normalization_limits_and_v2_rational_roundtrip(tmp_path):
    for limits in ({'max_records': 0}, {'max_events': 0}, {'max_input_bytes': 2}):
        with pytest.raises(ValueError, match='limit'):
            normalize_records([book_record()], instruments(), initial_session='clip', **limits)
    path = raw_file(tmp_path)
    with pytest.raises(ValueError, match='byte limit'):
        list(iter_merged_events([path], instruments(), initial_session='clip', max_line_bytes=5))
    from backtester.data.cache import decode_event, encode_event
    event = NormalizedEvent(7, 5, 'ticker', 1, Ticker('X', 1, True, Fraction(7, 3), Fraction(-1, 100), 90))
    assert decode_event(encode_event(event)) == event


def test_quality_invalid_duration_crossings_and_tail():
    events = [market(10), market(20, uid=2, bids=((102, 1),), asks=()),
              market(40), NormalizedEvent(50, 50, 'disconnected', 5)]
    report = data_quality(events, INST, end_time_ns=70)
    assert report['symbols']['X']['invalid_ns'] == 40
    assert report['symbols']['X']['crossed_count'] == 1
    assert [g['reason'] for g in report['gaps']] == ['crossed_book', 'disconnected marker']


def test_snapshot_pagination_provenance_and_conservative_cap():
    item = dict(symbol='X', contractType='LinearPerpetual', quoteCoin='USDT', settleCoin='USDT',
                priceFilter={'tickSize': '0.1'}, lotSizeFilter=dict(qtyStep='0.01', minOrderQty='0.01',
                minNotionalValue='5', maxOrderQty='100', maxMktOrderQty='20'))
    calls = []
    def request(url):
        calls.append(url)
        return dict(retCode=0, result=dict(category='linear', list=[item] if len(calls) == 1 else [],
                                          nextPageCursor='next' if len(calls) == 1 else ''))
    snapshot = fetch_snapshot(request=request)
    assert 'cursor=next' in calls[1]
    assert str(load_snapshot(snapshot)['X'].max_qty) == '20'
    snapshot['pages'][0]['result']['list'][0]['priceFilter']['tickSize'] = '2'
    with pytest.raises(ValueError, match='checksum'):
        load_snapshot(snapshot)
    with pytest.raises(ValueError, match='cursor'):
        fetch_snapshot(request=lambda url: dict(retCode=0, result=dict(category='linear', list=[], nextPageCursor='same')))
