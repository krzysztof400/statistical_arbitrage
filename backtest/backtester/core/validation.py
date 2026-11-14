from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from ..data.parser import Instrument, checked_integer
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
        try:
            checked_integer(order.quantity, minimum=1, label="order quantity")
            if order.price is not None:
                checked_integer(order.price, minimum=1, label="order price")
        except ValueError as exc:
            return ValidationResult(False, 10001, str(exc))
        if order.side not in ("Buy", "Sell"):
            return ValidationResult(False, 10001, "invalid side")
        if order.order_type not in ("Limit", "Market", "IOC", "FOK", "PostOnly"):
            return ValidationResult(False, 10001, "invalid order type")
        quantity = order.quantity * Fraction(instrument.qty_step)
        if quantity < Fraction(instrument.min_qty):
            return ValidationResult(False, 10001, "quantity is below minOrderQty")
        if instrument.max_qty is not None and quantity > Fraction(instrument.max_qty):
            return ValidationResult(False, 10001, "quantity exceeds maxOrderQty")
        if Fraction(instrument.min_notional) > 0 and order.price is not None:
            notional = order.price * order.quantity * instrument.scale
            if notional < Fraction(instrument.min_notional):
                return ValidationResult(False, 10001, "notional is below minNotionalValue")
        return ValidationResult(True)
