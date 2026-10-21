from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .matching import Fill, Side


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    position: int
    average_entry: int | None
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    equity: Decimal


class LinearAccount:
    """Integer position accounting; Decimal is used only at the reporting boundary."""

    def __init__(self, wallet_balance: Decimal | str = Decimal("0"), *, maker_bps: Decimal | str = "0", taker_bps: Decimal | str = "0") -> None:
        self.wallet_balance = Decimal(wallet_balance)
        self.maker_bps = Decimal(maker_bps)
        self.taker_bps = Decimal(taker_bps)
        self.position = 0
        self.average_entry: int | None = None
        self.realized_pnl = Decimal("0")
        self.unrealized_pnl = Decimal("0")
        self.fees = Decimal("0")
        self.funding = Decimal("0")
        self.mark_price: int | None = None

    def apply_fill(self, fill: Fill) -> None:
        signed_quantity = fill.quantity if fill.side == "Buy" else -fill.quantity
        fee_bps = self.maker_bps if fill.liquidity == "maker" else self.taker_bps
        self.fees += self._notional(fill.price, fill.quantity) * fee_bps / Decimal("10000")
        if self.position == 0 or (self.position > 0) == (signed_quantity > 0):
            old_abs = abs(self.position)
            new_abs = old_abs + abs(signed_quantity)
            weighted = (Decimal(self.average_entry or fill.price) * old_abs) + Decimal(fill.price) * abs(signed_quantity)
            self.average_entry = int(weighted / new_abs)
            self.position += signed_quantity
            return
        closing = min(abs(self.position), abs(signed_quantity))
        direction = Decimal("1") if self.position > 0 else Decimal("-1")
        self.realized_pnl += (Decimal(fill.price) - Decimal(self.average_entry or fill.price)) * closing * direction
        self.position += signed_quantity
        if self.position == 0:
            self.average_entry = None
        elif (self.position > 0) == (signed_quantity > 0):
            self.average_entry = fill.price

    def apply_funding(self, rate: Decimal | str, mark_price: int) -> Decimal:
        payment = self._notional(mark_price, abs(self.position)) * Decimal(rate)
        self.funding -= payment if self.position > 0 else -payment
        return -payment if self.position > 0 else payment

    def mark(self, price: int | None) -> None:
        self.mark_price = price
        if price is None or self.position == 0 or self.average_entry is None:
            self.unrealized_pnl = Decimal("0")
        else:
            self.unrealized_pnl = (Decimal(price) - Decimal(self.average_entry)) * abs(self.position) * (Decimal("1") if self.position > 0 else Decimal("-1"))

    def snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(
            self.position,
            self.average_entry,
            self.realized_pnl,
            self.unrealized_pnl,
            self.fees,
            self.funding,
            self.wallet_balance + self.realized_pnl + self.unrealized_pnl - self.fees + self.funding,
        )

    @staticmethod
    def _notional(price: int, quantity: int) -> Decimal:
        return Decimal(price) * Decimal(quantity)
