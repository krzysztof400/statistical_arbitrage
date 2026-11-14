import gzip
import json
from dataclasses import asdict, replace

import pytest

from backtester.data.books import LocalBook
from backtester.data.parser import Instrument, NormalizationError, parse_record
from backtester.data.reader import RawRecord, ReplayDiagnostics, checked_replay, iter_merged_events, normalize_records
from test_contract_fixtures import load


def instruments():
    return {v['symbol']: Instrument.from_strings(v['symbol'], v['tick_size'], v['qty_step'])
            for v in load('instruments.json')['instruments']}


def records(values):
    return [RawRecord(int(r['recv_ns']), json.dumps(r['message']), tuple(r['source']), r['session_order']) for r in values]


def portable(event):
    payload = asdict(event.payload) if event.payload is not None else None
    if payload:
        for key in ('update_id', 'sequence', 'trade_time_ns', 'price', 'quantity'):
            if key in payload:
                payload[key] = str(payload[key])
        for key in ('bids', 'asks'):
            if key in payload:
                payload[key] = [[str(p), str(q)] for p, q in payload[key]]
    return dict(source=[event.file_order, event.line_no, event.item_index],
                session_order=event.session_order, session_id=event.session_id,
                recv_ns=str(event.recv_ns), time_ns=str(event.time_ns), time_source=event.time_source,
                kind=event.kind, payload=payload)


def test_gzip_runtime_conforms_to_all_replay_fields_and_books(tmp_path):
    fixture = load('replay.json')
    by_file = {}
    mapping = {}
    for record in fixture['records']:
        file, line = record.get('stored_at', record['source'])
        by_file.setdefault(file, {})[line] = record
        mapping[file, line] = (*record['source'], record['session_order'])
    paths = []
    for file, lines in sorted(by_file.items()):
        path = tmp_path / f'{file}.gz'
        with gzip.open(path, 'wt') as target:
            for line, record in sorted(lines.items()):
                target.write(record['recv_ns'] + '\t' + json.dumps(record['message']) + '\n')
        paths.append(path)
    diag = ReplayDiagnostics()
    events = list(iter_merged_events(paths, instruments(), sessions=fixture['sessions'], source_mapping=mapping, diagnostics=diag))
    assert [portable(e) for e in events] == fixture['expected_events']
    assert diag.duplicates == fixture['expected_duplicate_count']
    books = {s: LocalBook(s) for s in instruments()}
    for index, event in enumerate(events):
        if event.kind in ('connected', 'disconnected'):
            for book in books.values():
                book.invalidate(event.kind)
        elif event.kind == 'book':
            books[event.payload.symbol].apply(event.payload)
        for check in fixture['expected_book_checks']:
            if check['after_event'] == index:
                book = books[check['symbol']]
                assert book.valid == check['valid']
                assert [None if p is None else str(p) for p in (book.best_bid, book.best_ask)] == [check['best_bid'], check['best_ask']]


@pytest.mark.parametrize('case', load('rejections.json')['cases'], ids=lambda c: c['name'])
def test_rejections_use_runtime_and_source(case):
    with pytest.raises(NormalizationError) as error:
        normalize_records(records(case['records']), instruments(), sessions=['s0'])
    assert error.value.code == case['expected_error']
    assert list(error.value.source) == case['expected_source']


def book_record(time=10, uid=10, seq=10, kind='snapshot'):
    raw = dict(topic='orderbook.50.AAAUSDT', type=kind, cts=time,
               data=dict(s='AAAUSDT', u=uid, seq=seq, b=[['100', '0.003']], a=[['101', '0.003']]))
    return RawRecord(100, json.dumps(raw), (0, 1))


def test_sort_regression_conflicts_epochs_and_late_guard():
    first = book_record()
    delta = replace(book_record(11, 12, 12, 'delta'), source=(0, 2))
    events = normalize_records([delta, first], instruments(), initial_session='s0')
    book = LocalBook('AAAUSDT')
    assert all(book.apply(e.payload) for e in events)
    with pytest.raises(NormalizationError, match='late_event'):
        list(checked_replay(reversed(events)))
    with pytest.raises(NormalizationError, match='book_time_regression'):
        normalize_records([first, replace(delta, message=delta.message.replace('"cts": 11', '"cts": 9'))], instruments(), initial_session='s0')
    reset = replace(book_record(12), source=(0, 3))
    result = normalize_records([first, delta, reset], instruments(), initial_session='s0')
    assert [e.payload.reset_epoch for e in result] == [1, 1, 2]
    conflict = replace(first, source=(0, 2), message=first.message.replace('0.003', '0.004'))
    with pytest.raises(NormalizationError, match='conflicting_duplicate'):
        normalize_records([first, conflict], instruments(), initial_session='s0')


@pytest.mark.parametrize('value', [None, True, 1.2, '10', -1])
def test_invalid_timestamp_types(value):
    record = book_record()
    raw = json.loads(record.message)
    raw['cts'] = value
    with pytest.raises(NormalizationError, match='invalid_timestamp'):
        parse_record(100, json.dumps(raw), instruments())


def test_sessions_are_reconstructed_and_overlap_fails():
    marker = RawRecord(100, '{"_meta":"connected"}', (0, 1))
    market = replace(book_record(), source=(0, 2))
    second = replace(marker, source=(0, 3))
    diag = ReplayDiagnostics()
    events = normalize_records([marker, market, second, replace(market, source=(0, 4))], instruments(), diagnostics=diag)
    assert diag.implicit_closes == 1
    assert [e.session_id for e in events] == ['s0', 's0', 's1', 's1']
    with pytest.raises(NormalizationError, match='session_time_overlap'):
        normalize_records([marker, market, second, replace(book_record(9), source=(0, 4))], instruments())


def test_dataset_is_validated_before_first_yield_and_physical_lines_retained(tmp_path):
    path = tmp_path / 'bad.gz'
    first = book_record()
    with gzip.open(path, 'wt') as target:
        target.write('100\t' + first.message + '\n\n')
    with pytest.raises(ValueError, match=':2:'):
        next(iter_merged_events([path], instruments(), initial_session='s0'))


@pytest.mark.parametrize('change', [('p', '100.1'), ('p', 100.0), ('p', '0'), ('v', '0'), ('v', '-1'), ('i', ''), ('S', 'Other')])
def test_invalid_trades(change):
    trade = dict(s='AAAUSDT', T=10, S='Buy', p='100', v='0.001', i='x')
    trade[change[0]] = change[1]
    with pytest.raises(ValueError):
        parse_record(100, json.dumps(dict(topic='publicTrade.AAAUSDT', data=[trade])), instruments())


def test_unknown_schema_and_clipped_session_requirements():
    with pytest.raises(ValueError, match='schema_version'):
        normalize_records([], instruments(), schema_version=999)
    with pytest.raises(NormalizationError, match='missing_initial_session'):
        normalize_records([book_record()], instruments())


def test_book_invalidations_clear_liquidity_and_require_snapshot():
    first = parse_record(100, book_record().message, instruments())[0].payload
    book = LocalBook('AAAUSDT')
    assert book.apply(first)
    assert not book.apply(replace(first, is_snapshot=False, update_id=12, sequence=9))
    assert book.best_bid is None and book.bids == {}
    assert not book.apply(replace(first, is_snapshot=False, update_id=13, sequence=13))
    assert book.apply(first)
    assert not book.apply(replace(first, is_snapshot=False, update_id=14, sequence=14, asks=((202, 0),)))
    assert not book.valid and not book.asks
    assert book.apply(first)
    assert not book.apply(replace(first, bids=((202, 1),)))
    assert not book.valid and not book.bids
