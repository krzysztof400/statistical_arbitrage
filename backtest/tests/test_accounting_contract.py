from dataclasses import replace
from decimal import localcontext
from fractions import Fraction

import pytest

from backtester.core.accounting import LinearAccount, format_usdt
from backtester.core.exchange import TakerExchange
from backtester.core.matching import Fill, Order
from backtester.core.validation import OrderValidator
from backtester.data.books import LocalBook
from backtester.data.models import BookUpdate
from test_contract_fixtures import load
from test_replay_contract import instruments


def account(**kwargs):
    fixture = load('accounting.json')
    return LinearAccount(fixture['initial_cash'], instruments=instruments(),
                         maker_bps=fixture['maker_bps'], taker_bps=fixture['taker_bps'], **kwargs)


def test_runtime_accounting_matches_every_golden_checkpoint_and_total():
    fixture = load('accounting.json')
    portfolio = account()
    notionals = []
    for index, action in enumerate(fixture['actions']):
        symbol = action['symbol']
        if action['kind'] == 'fill':
            fill = Fill(str(index), symbol, action['side'], int(action['price']), int(action['quantity']), action['liquidity'])
            notionals.append(portfolio.notional(symbol, fill.price, fill.quantity))
            portfolio.apply_fill(fill)
        elif action['kind'] == 'mark':
            portfolio.mark(Fraction(action['price']), symbol=symbol)
        elif action['kind'] == 'funding':
            portfolio.apply_funding(action['rate'], Fraction(action['mark']), symbol=symbol)
        for check in fixture['expected_checkpoints']:
            if check['after_action'] == index:
                state = portfolio.snapshot(check['symbol'])
                assert state.position == int(check['position'])
                assert state.basis == Fraction(check['basis'])
                assert state.average_entry == Fraction(check['average_entry_ticks'])
                assert state.realized_pnl == Fraction(check['realized'])
                assert portfolio.snapshot().equity == check['equity']
    assert notionals == [Fraction(v) for v in fixture['expected_fill_notionals']]
    for expected in fixture['expected_positions']:
        state = portfolio.snapshot(expected['symbol'])
        assert state.position == int(expected['position'])
        for attribute, key in [('basis', 'basis'), ('average_entry', 'average_entry_ticks'),
                               ('mark_price', 'mark'), ('realized_pnl', 'realized'),
                               ('unrealized_pnl', 'unrealized'), ('fees', 'fees'), ('funding', 'funding')]:
            assert getattr(state, attribute) == Fraction(expected[key])
    total = portfolio.snapshot()
    for attribute, key in [('realized_pnl', 'realized'), ('unrealized_pnl', 'unrealized'),
                           ('fees', 'fees'), ('funding', 'funding'), ('cash', 'cash'), ('equity', 'equity')]:
        assert getattr(total, attribute) == Fraction(fixture['expected_totals'][key])
    assert total.initial_cash == 100
    assert format_usdt(total.equity) == fixture['expected_equity_display']
    for case in fixture['fee_cases']:
        independent = account()
        independent.apply_fill(Fill('fee', case['symbol'], 'Buy', int(case['price']), int(case['quantity']), case['liquidity']))
        assert independent.snapshot().fees == Fraction(case['expected_fee'])


@pytest.mark.parametrize('case', load('accounting.json')['rounding_cases'])
def test_runtime_reporting_rounds_exactly(case):
    with localcontext() as ctx:
        ctx.prec = 3
        assert format_usdt(Fraction(case['exact'])) == case['display']


def test_marks_revalue_after_fills_partial_closes_flatten_and_reversal():
    portfolio = account()
    symbol = 'AAAUSDT'
    portfolio.mark(Fraction(401, 2), symbol=symbol)
    portfolio.apply_fill(Fill('a', symbol, 'Buy', 200, 3))
    assert portfolio.snapshot(symbol).unrealized_pnl == Fraction(3, 4000)
    before = portfolio.snapshot()
    portfolio.apply_fill(Fill('b', symbol, 'Sell', 200, 1))
    assert portfolio.snapshot(symbol).unrealized_pnl == Fraction(1, 2000)
    assert before.positions[symbol].position == 3  # immutable historical view
    portfolio.apply_fill(Fill('c', symbol, 'Sell', 202, 3))
    state = portfolio.snapshot(symbol)
    assert state.position == -1 and state.basis == Fraction(101, 1000)
    assert state.unrealized_pnl == Fraction(3, 4000)
    portfolio.apply_fill(Fill('d', symbol, 'Buy', 198, 1))
    state = portfolio.snapshot(symbol)
    assert (state.position, state.basis, state.average_entry, state.unrealized_pnl) == (0, 0, None, 0)
    portfolio.mark(None, symbol=symbol)
    assert portfolio.snapshot().equity is not None
    portfolio.apply_fill(Fill('e', symbol, 'Buy', 200, 1))
    assert portfolio.snapshot().equity is None
    portfolio.mark(201, symbol=symbol)
    assert portfolio.snapshot().equity is not None
    with pytest.raises(TypeError):
        before.positions[symbol] = state


@pytest.mark.parametrize('changes', [dict(price=0), dict(price=1.2), dict(quantity=0),
                                     dict(quantity=-1), dict(quantity=True), dict(side='Other'),
                                     dict(symbol='UNKNOWN'), dict(liquidity='unknown'), dict(price=2**63)])
def test_invalid_fill_is_atomic(changes):
    portfolio = account()
    before = portfolio.snapshot()
    with pytest.raises(ValueError):
        portfolio.apply_fill(replace(Fill('bad', 'AAAUSDT', 'Buy', 200, 1), **changes))
    assert portfolio.snapshot() == before


def test_exact_arithmetic_independent_of_decimal_context_and_position_overflow():
    portfolio = account()
    with localcontext() as ctx:
        ctx.prec = 2
        portfolio.apply_fill(Fill('a', 'AAAUSDT', 'Buy', 200, 1))
        portfolio.apply_fill(Fill('b', 'AAAUSDT', 'Buy', 201, 2))
        assert portfolio.snapshot('AAAUSDT').average_entry == Fraction(602, 3)
    large = LinearAccount(instruments={'AAAUSDT': instruments()['AAAUSDT']})
    large.apply_fill(Fill('large', 'AAAUSDT', 'Buy', 200, 2**63 - 1))
    before = large.snapshot()
    with pytest.raises(ValueError, match='overflow'):
        large.apply_fill(Fill('extra', 'AAAUSDT', 'Buy', 200, 1))
    assert large.snapshot() == before


def test_exchange_applies_symbol_scales_and_rejects_mismatched_metadata():
    metadata = instruments()
    portfolio = account()
    books = {}
    for symbol, price in [('AAAUSDT', 200), ('BBBUSDT', 40)]:
        book = books[symbol] = LocalBook(symbol)
        book.apply(BookUpdate(symbol, 1, 1, True, ((price - 1, 3),), ((price, 3),)))
    exchange = TakerExchange(books, OrderValidator(metadata), portfolio)
    assert exchange.submit(Order('a', 'AAAUSDT', 'Buy', 1, 'Market'), 1).accepted
    assert exchange.submit(Order('b', 'BBBUSDT', 'Buy', 2, 'Market'), 2).accepted
    assert portfolio.snapshot('AAAUSDT').basis == Fraction(1, 10)
    assert portfolio.snapshot('BBBUSDT').basis == 2
    assert portfolio.snapshot().fees == Fraction(21, 10000)
    assert portfolio.snapshot().equity is None
    with pytest.raises(ValueError, match='metadata disagree'):
        TakerExchange(books, OrderValidator({'AAAUSDT': metadata['AAAUSDT']}), portfolio)
    with pytest.raises(ValueError, match='symbol'):
        portfolio.mark(200)
    with pytest.raises(ValueError, match='symbol'):
        _ = portfolio.position


@pytest.mark.parametrize('field,value', [('price', 0), ('price', True), ('price', 1.5),
                                         ('quantity', 1.5), ('quantity', True), ('quantity', 2**63)])
def test_exchange_validation_rejects_non_integer_or_out_of_range_units(field, value):
    validator = OrderValidator(instruments())
    order = Order('bad', 'AAAUSDT', 'Buy', 1, 'Limit', price=200)
    assert not validator.validate(replace(order, **{field: value})).accepted


def test_order_limits_are_compared_exactly_without_flooring():
    metadata = instruments()
    metadata['AAAUSDT'] = replace(metadata['AAAUSDT'], min_qty='0.0015', min_notional='0.2010000000000000000001')
    validator = OrderValidator(metadata)
    assert not validator.validate(Order('min-qty', 'AAAUSDT', 'Buy', 1, 'Limit', price=1000)).accepted
    with localcontext() as ctx:
        ctx.prec = 2
        assert not validator.validate(Order('min-notional', 'AAAUSDT', 'Buy', 2, 'Limit', price=201)).accepted
        assert validator.validate(Order('valid', 'AAAUSDT', 'Buy', 2, 'Limit', price=202)).accepted


@pytest.mark.parametrize('value', [0, -1, True, 1.2, 2**63])
def test_invalid_marks_and_funding_do_not_mutate_state(value):
    portfolio = account()
    portfolio.apply_fill(Fill('a', 'AAAUSDT', 'Buy', 200, 1))
    before = portfolio.snapshot()
    with pytest.raises(ValueError):
        portfolio.mark(value, symbol='AAAUSDT')
    with pytest.raises(ValueError):
        portfolio.apply_funding('0.01', value, symbol='AAAUSDT')
    assert portfolio.snapshot() == before


def test_funding_both_directions_and_invalid_rate_is_atomic():
    portfolio = account()
    portfolio.apply_fill(Fill('a', 'AAAUSDT', 'Buy', 200, 2))
    portfolio.apply_fill(Fill('b', 'BBBUSDT', 'Sell', 40, 2))
    assert portfolio.apply_funding('-0.01', Fraction(401, 2), symbol='AAAUSDT') == Fraction(401, 200000)
    assert portfolio.apply_funding('-0.01', 40, symbol='BBBUSDT') == Fraction(-1, 50)
    before = portfolio.snapshot()
    for rate in ['NaN', 'Infinity', 0.1, True]:
        with pytest.raises(ValueError):
            portfolio.apply_funding(rate, 200, symbol='AAAUSDT')
    assert portfolio.snapshot() == before


def test_reporting_large_rational_and_tie_does_not_lose_precision():
    value = Fraction(10**40) + Fraction(3, 200_000_000)
    with localcontext() as ctx:
        ctx.prec = 2
        assert format_usdt(value) == str(10**40) + '.00000002'
