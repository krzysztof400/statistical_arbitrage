from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..data.parser import Instrument
from .matching import Order


@dataclass(frozen=True, slots=True)
class ValidationResult:
    accepted: bool
    ret_code: int | None = None
    ret_msg: str | None = None


class OrderValidator:
    """Validate instrument constraints without inventing exchange limits."""

    def __init__(self, instruments: dict[str, Instrument]) -> None:
        self.instruments = instruments

    def validate(self, order: Order) -> ValidationResult:
        instrument = self.instruments.get(order.symbol)
        if instrument is None:
            return ValidationResult(False, 10001, "unknown symbol")
        if order.price is not None and order.price < 0:
            return ValidationResult(False, 10001, "price must be non-negative")
        minimum_lots = _units(instrument.min_qty, instrument.qty_step)
        if order.quantity < minimum_lots:
            return ValidationResult(False, 10001, "quantity is below minOrderQty")
        if instrument.max_qty is not None and order.quantity > _units(instrument.max_qty, instrument.qty_step):
            return ValidationResult(False, 10001, "quantity exceeds maxOrderQty")
        if instrument.min_notional > 0 and order.price is not None:
            notional = Decimal(order.price) * instrument.tick_size * Decimal(order.quantity) * instrument.qty_step
            if notional < instrument.min_notional:
                return ValidationResult(False, 10001, "notional is below minNotionalValue")
        return ValidationResult(True)


def _units(value: Decimal, step: Decimal) -> int:
    return int(value / step)
