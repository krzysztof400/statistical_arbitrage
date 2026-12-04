from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Iterator

from .models import BookUpdate, NormalizedEvent, Trade, Ticker

INT64_MAX = 2**63 - 1


class NormalizationError(ValueError):
    def __init__(self, code: str, source: tuple[int, int] | None = None, detail: str = "") -> None:
        self.code, self.source = code, source
        super().__init__(f"{code} at {source}: {detail}")


def checked_integer(value: Any, *, minimum: int = 0, label: str = "integer") -> int:
    if type(value) is not int or not minimum <= value <= INT64_MAX:
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def exact_decimal(value: Any) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("decimal must be a string, integer or Decimal")
    decimal = Decimal(value)
    if not decimal.is_finite():
        raise ValueError("decimal must be finite")
    return Fraction(decimal)


@dataclass(frozen=True, slots=True)
class Instrument:
    symbol: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal = Decimal("0")
    min_notional: Decimal = Decimal("0")
    max_qty: Decimal | None = None
    venue: str = "bybit"
    category: str = "linear"
    quote_coin: str = "USDT"
    settle_coin: str = "USDT"

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise ValueError("missing symbol")
        if (self.venue, self.category, self.quote_coin, self.settle_coin) != ("bybit", "linear", "USDT", "USDT"):
            raise ValueError("unsupported instrument product/currency")
        if exact_decimal(self.tick_size) <= 0 or exact_decimal(self.qty_step) <= 0:
            raise ValueError("instrument scales must be positive")
        for limit in (self.min_qty, self.min_notional, self.max_qty):
            if limit is not None and exact_decimal(limit) < 0:
                raise ValueError("instrument limits must be nonnegative")

    @classmethod
    def from_strings(cls, symbol: str, tick_size: str, qty_step: str, *,
                     min_qty: str = "0", min_notional: str = "0", max_qty: str | None = None,
                     venue: str = "bybit", category: str = "linear",
                     quote_coin: str = "USDT", settle_coin: str = "USDT") -> Instrument:
        for value in (tick_size, qty_step, min_qty, min_notional, max_qty):
            if value is not None and not isinstance(value, str):
                raise ValueError("metadata decimals must be strings")
        return cls(symbol, Decimal(tick_size), Decimal(qty_step), Decimal(min_qty),
                   Decimal(min_notional), Decimal(max_qty) if max_qty is not None else None,
                   venue, category, quote_coin, settle_coin)

    @property
    def scale(self) -> Fraction:
        return Fraction(self.tick_size) * Fraction(self.qty_step)

    def price_to_ticks(self, value: Any) -> int:
        return _scaled_units(value, self.tick_size, minimum=1)

    def quantity_to_lots(self, value: Any) -> int:
        return _scaled_units(value, self.qty_step, minimum=0)


def _scaled_units(value: Any, step: Decimal, *, minimum: int) -> int:
    units = exact_decimal(value) / Fraction(step)
    if units.denominator != 1:
        raise NormalizationError("off_grid", detail=f"{value!r} at step {step}")
    return checked_integer(units.numerator, minimum=minimum)


def _levels(values: Any, instrument: Instrument, side: str) -> tuple[tuple[int, int], ...]:
    if not isinstance(values, list):
        raise ValueError(f"{side} levels must be an array")
    result = []
    seen = set()
    for level in values:
        if not isinstance(level, list) or len(level) != 2:
            raise ValueError("invalid book level")
        price, size = instrument.price_to_ticks(level[0]), instrument.quantity_to_lots(level[1])
        if price in seen:
            raise ValueError("repeated price on same side")
        seen.add(price)
        result.append((price, size))
    return tuple(sorted(result, reverse=side == "bid"))


def _instrument(data: dict, topic: str, instruments: dict[str, Instrument]) -> Instrument:
    symbol = data.get("s")
    if not isinstance(symbol, str) or symbol != topic.split(".")[-1]:
        raise NormalizationError("symbol_mismatch")
    if symbol not in instruments or instruments[symbol].symbol != symbol:
        raise ValueError(f"missing instrument metadata for {symbol}")
    return instruments[symbol]


def _timestamp(data: dict, field: str) -> int:
    if field not in data:
        raise NormalizationError("missing_timestamp")
    value = data[field]
    if type(value) is not int or value < 0:
        raise NormalizationError("invalid_timestamp")
    if value > INT64_MAX // 1_000_000:
        raise NormalizationError("timestamp_overflow")
    return value * 1_000_000


def parse_message(recv_ns: int, message: str | bytes, instruments: dict[str, Instrument],
                  ordinal: int, *, schema_version: int = 1) -> Iterator[NormalizedEvent]:
    # Materialize the complete record before exposing even its first trade.
    yield from parse_record(recv_ns, message, instruments, ordinal, schema_version=schema_version)


def parse_record(recv_ns: int, message: str | bytes, instruments: dict[str, Instrument],
                 ordinal: int = 0, *, schema_version: int = 1,
                 select_instruments: bool = False) -> tuple[NormalizedEvent, ...]:
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise ValueError("unsupported schema_version")
    checked_integer(recv_ns, label="recv_ns")
    raw = json.loads(message)
    if not isinstance(raw, dict):
        raise ValueError("record message must be an object")
    marker = raw.get("_meta")
    if marker in ("connected", "disconnected"):
        return (NormalizedEvent(recv_ns, 0, marker, ordinal, time_source="session_anchor"),)
    topic = raw.get("topic", "")
    if not isinstance(topic, str):
        return ()
    if select_instruments:
        parts = topic.split(".")
        expected_parts = {"orderbook": 3, "publicTrade": 2, "tickers": 2}
        if len(parts) == expected_parts.get(parts[0]) and parts[-1] not in instruments:
            return ()
    if topic.startswith("tickers.") and schema_version == 2:
        data = raw.get("data")
        if len(topic.split(".")) != 2 or not isinstance(data, dict) or raw.get("type") not in ("snapshot", "delta"):
            raise ValueError("invalid ticker topic/type/data")
        symbol = data.get("symbol")
        if symbol != topic.split(".")[-1] or symbol not in instruments or instruments[symbol].symbol != symbol:
            raise NormalizationError("symbol_mismatch")
        inst = instruments[symbol]
        mark = exact_decimal(data["markPrice"]) / Fraction(inst.tick_size) if "markPrice" in data else None
        if mark is not None and not 0 < mark <= INT64_MAX:
            raise ValueError("invalid ticker mark")
        rate = exact_decimal(data["fundingRate"]) if "fundingRate" in data else None
        funding = data.get("nextFundingTime")
        if "nextFundingTime" in data:
            if not isinstance(funding, str) or not funding.isdecimal():
                raise ValueError("invalid nextFundingTime")
            funding = _timestamp({"funding": int(funding)}, "funding")
        time = _timestamp(raw, "ts")
        ticker = Ticker(symbol, checked_integer(raw.get("cs"), label="cs"),
                        raw["type"] == "snapshot", mark, rate, funding)
        return (NormalizedEvent(recv_ns, time, "ticker", ordinal, ticker, "ts"),)
    if topic.startswith("orderbook."):
        if len(topic.split(".")) != 3 or raw.get("type") not in ("snapshot", "delta"):
            raise ValueError("invalid orderbook topic/type")
        data = raw.get("data")
        if not isinstance(data, dict):
            raise ValueError("orderbook data must be an object")
        inst = _instrument(data, topic, instruments)
        time = _timestamp(raw, "cts")
        uid = checked_integer(data.get("u"), label="u")
        seq = checked_integer(data.get("seq"), label="seq")
        update = BookUpdate(inst.symbol, uid, seq, raw["type"] == "snapshot" or uid == 1,
                            _levels(data.get("b"), inst, "bid"), _levels(data.get("a"), inst, "ask"), topic)
        return (NormalizedEvent(recv_ns, time, "book", ordinal, update, "cts"),)
    if topic.startswith("publicTrade."):
        if len(topic.split(".")) != 2 or not isinstance(raw.get("data"), list):
            raise ValueError("invalid trade topic/data")
        events = []
        for index, data in enumerate(raw["data"]):
            if not isinstance(data, dict):
                raise ValueError("invalid trade item")
            inst = _instrument(data, topic, instruments)
            time = _timestamp(data, "T")
            if data.get("S") not in ("Buy", "Sell") or not isinstance(data.get("i"), str) or not data["i"]:
                raise ValueError("invalid trade side/id")
            quantity = inst.quantity_to_lots(data.get("v"))
            checked_integer(quantity, minimum=1)
            trade = Trade(inst.symbol, time, data["S"], inst.price_to_ticks(data.get("p")), quantity, data["i"])
            events.append(NormalizedEvent(recv_ns, time, "trade", ordinal, trade, "T", item_index=index))
        return tuple(events)
    return ()
