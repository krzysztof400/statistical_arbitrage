from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any, Iterator

from .models import BookUpdate, NormalizedEvent, Trade


@dataclass(frozen=True, slots=True)
class Instrument:
    symbol: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal = Decimal("0")
    min_notional: Decimal = Decimal("0")
    max_qty: Decimal | None = None

    @classmethod
    def from_strings(
        cls,
        symbol: str,
        tick_size: str,
        qty_step: str,
        *,
        min_qty: str = "0",
        min_notional: str = "0",
        max_qty: str | None = None,
    ) -> Instrument:
        return cls(
            symbol,
            Decimal(tick_size),
            Decimal(qty_step),
            Decimal(min_qty),
            Decimal(min_notional),
            Decimal(max_qty) if max_qty is not None else None,
        )

    def price_to_ticks(self, value: str | int | float | Decimal) -> int:
        return _scaled_units(value, self.tick_size, "price")

    def quantity_to_lots(self, value: str | int | float | Decimal) -> int:
        return _scaled_units(value, self.qty_step, "quantity")


def _scaled_units(value: str | int | float | Decimal, step: Decimal, label: str) -> int:
    if step <= 0:
        raise ValueError(f"{label} step must be positive")
    decimal_value = Decimal(str(value))
    units = decimal_value / step
    integral = units.to_integral_value(rounding=ROUND_DOWN)
    if integral != units:
        raise ValueError(f"{label} {value!r} is not aligned to step {step}")
    return int(integral)


def _levels(values: Any, instrument: Instrument, label: str) -> tuple[tuple[int, int], ...]:
    if values is None:
        return ()
    result: list[tuple[int, int]] = []
    for level in values:
        if not isinstance(level, (list, tuple)) or len(level) != 2:
            raise ValueError(f"invalid {label} level: {level!r}")
        price = instrument.price_to_ticks(level[0])
        size = instrument.quantity_to_lots(level[1])
        if size < 0:
            raise ValueError(f"negative {label} size: {level!r}")
        result.append((price, size))
    return tuple(result)


def _symbol(data: dict[str, Any]) -> str:
    symbol = data.get("s") or data.get("symbol")
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("message data has no symbol")
    return symbol


def parse_message(
    recv_ns: int,
    message: str | bytes,
    instruments: dict[str, Instrument],
    ordinal: int,
) -> Iterator[NormalizedEvent]:
    raw = json.loads(message)
    if not isinstance(raw, dict):
        return
    marker = raw.get("_meta")
    if marker in {"connected", "disconnected"}:
        yield NormalizedEvent(recv_ns, recv_ns, marker, ordinal)
        return
    topic = raw.get("topic", "")
    if not isinstance(topic, str):
        return
    if topic.startswith("orderbook."):
        yield _parse_book(recv_ns, raw, instruments, ordinal)
    elif topic.startswith("publicTrade."):
        yield from _parse_trades(recv_ns, raw, instruments, ordinal)


def _parse_book(
    recv_ns: int,
    raw: dict[str, Any],
    instruments: dict[str, Instrument],
    ordinal: int,
) -> NormalizedEvent:
    data = raw.get("data")
    if not isinstance(data, dict):
        raise ValueError("orderbook message data must be an object")
    symbol = _symbol(data)
    try:
        instrument = instruments[symbol]
    except KeyError as exc:
        raise ValueError(f"missing instrument metadata for {symbol}") from exc
    update_id = int(data["u"])
    is_snapshot = raw.get("type") == "snapshot" or update_id == 1
    update = BookUpdate(
        symbol=symbol,
        update_id=update_id,
        sequence=int(data["seq"]) if data.get("seq") is not None else None,
        is_snapshot=is_snapshot,
        bids=_levels(data.get("b"), instrument, "bid"),
        asks=_levels(data.get("a"), instrument, "ask"),
    )
    event_time = int(raw.get("cts", raw.get("ts", recv_ns)))
    return NormalizedEvent(recv_ns, event_time, "book", ordinal, update)


def _parse_trades(
    recv_ns: int,
    raw: dict[str, Any],
    instruments: dict[str, Instrument],
    ordinal: int,
) -> Iterator[NormalizedEvent]:
    values = raw.get("data", [])
    if not isinstance(values, list):
        raise ValueError("trade message data must be a list")
    for index, value in enumerate(values):
        if not isinstance(value, dict):
            raise ValueError(f"invalid trade: {value!r}")
        symbol = _symbol(value)
        try:
            instrument = instruments[symbol]
        except KeyError as exc:
            raise ValueError(f"missing instrument metadata for {symbol}") from exc
        trade_time_ns = int(value["T"])
        trade = Trade(
            symbol=symbol,
            trade_time_ns=trade_time_ns,
            side=str(value["S"]),
            price=instrument.price_to_ticks(value["p"]),
            quantity=instrument.quantity_to_lots(value["v"]),
            trade_id=str(value["i"]),
        )
        yield NormalizedEvent(recv_ns, trade_time_ns, "trade", ordinal * 1_000_000 + index, trade)


def parse_record(
    recv_ns: int,
    message: str | bytes,
    instruments: dict[str, Instrument],
    ordinal: int = 0,
) -> tuple[NormalizedEvent, ...]:
    return tuple(parse_message(recv_ns, message, instruments, ordinal))
