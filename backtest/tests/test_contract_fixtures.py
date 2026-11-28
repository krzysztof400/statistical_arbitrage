"""Independent consistency checks for shared golden data.

Runtime conformance lives in test_replay_contract and test_accounting_contract;
The C++ engine_contracts CTest consumes the same golden vectors.
"""
from decimal import Decimal, ROUND_HALF_EVEN
from fractions import Fraction
import json
from pathlib import Path
import re

FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures' / 'contracts' / 'v1'


def load(name):
    data = json.loads((FIXTURES / name).read_text())
    assert data['schema_version'] == 1
    return data


def integer(value):
    assert isinstance(value, str) and re.fullmatch(r'0|-?[1-9][0-9]*', value)
    result = int(value)
    assert -(2**63) <= result < 2**63
    return result


def rational(value):
    result = Fraction(value)
    assert value == f'{result.numerator}/{result.denominator}'
    return result


def instruments():
    return {v['symbol']: v for v in load('instruments.json')['instruments']}


def scale(symbol):
    inst = instruments()[symbol]
    return Fraction(inst['tick_size']) * Fraction(inst['qty_step'])


def test_replay_golden_times_sources_scales_and_total_order():
    data = load('replay.json')
    records = {tuple(r['source']): r for r in data['records']}
    assert len(data['records']) - len(records) == data['expected_duplicate_count']
    keys = []
    for event in data['expected_events']:
        assert set(event) == {'source', 'session_order', 'session_id', 'recv_ns',
                             'time_ns', 'time_source', 'kind', 'payload'}
        file, line, item = event['source']
        assert file >= 0 and line >= 1 and item >= 0
        record = records[file, line]
        assert event['recv_ns'] == record['recv_ns']
        integer(event['recv_ns'])
        assert event['session_order'] == record['session_order']
        assert event['session_id'] == data['sessions'][event['session_order']]
        time = integer(event['time_ns'])
        priority = {'connected': 0, 'trade': 1, 'book': 2, 'disconnected': 3}
        keys.append((time, event['session_order'], priority[event['kind']], file, line, item))
        raw, payload = record['message'], event['payload']
        if event['kind'] == 'book':
            assert event['time_source'] == 'cts'
            assert time == raw['cts'] * 1_000_000
            assert payload['symbol'] == raw['data']['s']
            assert payload['topic'] == raw['topic']
            assert integer(payload['update_id']) == raw['data']['u']
            assert integer(payload['sequence']) == raw['data']['seq']
            assert payload['is_snapshot'] == (raw['type'] == 'snapshot' or raw['data']['u'] == 1)
            inst = instruments()[payload['symbol']]
            for side, wire_side in [('bids', 'b'), ('asks', 'a')]:
                actual = [(integer(p), integer(q)) for p, q in payload[side]]
                raw_levels = [(Fraction(p) / Fraction(inst['tick_size']),
                               Fraction(q) / Fraction(inst['qty_step']))
                              for p, q in raw['data'][wire_side]]
                assert actual == sorted(raw_levels, reverse=side == 'bids')
        elif event['kind'] == 'trade':
            trade = raw['data'][item]
            assert event['time_source'] == 'T'
            assert time == trade['T'] * 1_000_000 == integer(payload['trade_time_ns'])
            assert payload['trade_id'] == trade['i']
            assert payload['symbol'] == trade['s']
            assert payload['side'] == trade['S']
            inst = instruments()[payload['symbol']]
            assert integer(payload['price']) * Fraction(inst['tick_size']) == Fraction(trade['p'])
            assert integer(payload['quantity']) * Fraction(inst['qty_step']) == Fraction(trade['v'])
        else:
            assert event['time_source'] == 'session_anchor' and payload is None
            times = [int(e['time_ns']) for e in data['expected_events']
                     if e['session_id'] == event['session_id'] and e['kind'] in {'book', 'trade'}]
            assert time == (min(times) if event['kind'] == 'connected' else max(times))
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys))
    for check in data['expected_book_checks']:
        assert 0 <= check['after_event'] < len(keys)
        assert check['symbol'] in instruments()
        if check['valid']:
            assert integer(check['best_bid']) < integer(check['best_ask'])
        else:
            assert check['best_bid'] is None and check['best_ask'] is None


def test_accounting_golden_notional_fee_funding_and_equity_identities():
    data = load('accounting.json')
    fills = [a for a in data['actions'] if a['kind'] == 'fill']
    assert len(fills) == len(data['expected_fill_notionals'])
    fees = {symbol: Fraction(0) for symbol in instruments()}
    for fill, expected in zip(fills, data['expected_fill_notionals'], strict=True):
        notional = integer(fill['price']) * integer(fill['quantity']) * scale(fill['symbol'])
        assert notional == rational(expected)
        fees[fill['symbol']] += notional * Fraction(data[fill['liquidity'] + '_bps']) / 10000
    sums = {key: Fraction(0) for key in ('realized', 'unrealized', 'fees', 'funding')}
    for position in data['expected_positions']:
        symbol = position['symbol']
        lots = integer(position['position'])
        basis = rational(position['basis'])
        assert rational(position['average_entry_ticks']) * abs(lots) * scale(symbol) == basis
        mark = rational(position['mark'])
        direction = 1 if lots > 0 else -1
        assert rational(position['unrealized']) == direction * (abs(lots) * mark * scale(symbol) - basis)
        assert rational(position['fees']) == fees[symbol]
        funding = sum(-lots * rational(a['mark']) * scale(symbol) * Fraction(a['rate'])
                      for a in data['actions'] if a['kind'] == 'funding' and a['symbol'] == symbol)
        assert rational(position['funding']) == funding
        for key in sums:
            sums[key] += rational(position[key])
    totals = {key: rational(value) for key, value in data['expected_totals'].items()}
    assert all(totals[key] == value for key, value in sums.items())
    assert totals['cash'] == Fraction(data['initial_cash']) + sums['realized'] - sums['fees'] + sums['funding']
    assert totals['equity'] == totals['cash'] + sums['unrealized']
    for case in data['fee_cases']:
        assert rational(case['expected_fee']) == (integer(case['price']) * integer(case['quantity'])
            * scale(case['symbol']) * Fraction(data[case['liquidity'] + '_bps']) / 10000)


def test_partial_close_and_reversal_hand_calculation():
    data = load('accounting.json')
    opened, partial, reversal = data['expected_checkpoints']
    assert rational(opened['basis']) == Fraction('0.1') + Fraction('0.201')
    assert rational(opened['average_entry_ticks']) == Fraction(602, 3)
    released = Fraction(301, 3000)
    assert rational(partial['basis']) == Fraction(301, 1000) - released
    assert rational(partial['realized']) == Fraction('0.101') - released
    assert rational(reversal['realized']) == Fraction(1, 1500) + Fraction('0.198') - Fraction(301, 1500)
    assert rational(reversal['basis']) == Fraction('0.099')
    assert [integer(c['position']) for c in (opened, partial, reversal)] == [3, 2, -1]
    assert all(c['equity'] is None for c in data['expected_checkpoints'])


def test_reporting_rounds_half_even_without_changing_exact_values():
    data = load('accounting.json')
    for case in data['rounding_cases']:
        assert format(Decimal(case['exact']).quantize(Decimal('0.00000001'), rounding=ROUND_HALF_EVEN), 'f') == case['display']
    equity = rational(data['expected_totals']['equity'])
    assert Decimal(equity.numerator) / Decimal(equity.denominator) == Decimal(data['expected_equity_display'])


def test_rejection_vectors_have_explicit_source_and_error():
    cases = load('rejections.json')['cases']
    assert len({case['name'] for case in cases}) == len(cases)
    for case in cases:
        assert case['expected_error']
        assert case['expected_source'] in [r['source'] for r in case['records']]
        for record in case['records']:
            integer(record['recv_ns'])
            assert isinstance(record['message'], dict)
