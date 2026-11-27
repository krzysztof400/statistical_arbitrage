from __future__ import annotations

from dataclasses import dataclass, replace

from ..data.books import LocalBook
from .accounting import LinearAccount
from .matching import Fill, MatchResult, Order, TakerMatcher
from .ratelimit import RateLimiter
from .validation import OrderValidator


@dataclass(frozen=True, slots=True)
class ExchangeResult:
    accepted: bool
    fills: tuple[Fill, ...] = ()
    remaining: int = 0
    ret_code: int | None = None
    ret_msg: str | None = None


class TakerExchange:
    """Core exchange path: rate limit, instrument validation, then matching/accounting."""

    def __init__(
        self,
        books: dict[str, LocalBook],
        validator: OrderValidator,
        account: LinearAccount,
        *,
        rate_limiter: RateLimiter | None = None,
        matcher: TakerMatcher | None = None,
    ) -> None:
        if dict(account.instruments) != validator.instruments:
            raise ValueError("exchange/account instrument metadata disagree")
        self.books = books
        self.validator = validator
        self.account = account
        self.rate_limiter = rate_limiter
        self.matcher = matcher or TakerMatcher()

    def risk_reason(self, order: Order, *, exclude: str | None = None) -> str | None:
        return None

    def submit(self, order: Order, now_ns: int, *, charge_rate: bool = True) -> ExchangeResult:
        if charge_rate and self.rate_limiter is not None and not self.rate_limiter.allow("order", now_ns):
            return ExchangeResult(False, ret_code=10006, ret_msg="Too many visits")
        validation = self.validator.validate(order)
        if not validation.accepted:
            return ExchangeResult(False, ret_code=validation.ret_code, ret_msg=validation.ret_msg)
        book = self.books.get(order.symbol)
        if book is None:
            return ExchangeResult(False, ret_code=10001, ret_msg="unknown symbol")
        if not book.valid:
            return ExchangeResult(False, ret_msg="book is invalid")
        if order.price is None:
            reference = book.best_ask if order.side == "Buy" else book.best_bid
            validation = self.validator.validate(replace(order, order_type="Limit", price=reference))
            if not validation.accepted:
                return ExchangeResult(False, ret_code=validation.ret_code, ret_msg=validation.ret_msg)
        position = self.account.snapshot(order.symbol).position
        if order.reduce_only and (not (position > 0 and order.side == "Sell" or position < 0 and order.side == "Buy")
                                  or order.quantity > abs(position)):
            return ExchangeResult(False, ret_msg="reduce-only exceeds position")
        reason = self.risk_reason(order)
        if reason:
            return ExchangeResult(False, ret_msg=reason)
        result = self._execute(order, book)
        if result.rejected:
            return ExchangeResult(False, result.fills, result.remaining, 10001, result.reason)
        return ExchangeResult(True, result.fills, result.remaining)

    def _execute(self, order: Order, book: LocalBook) -> MatchResult:
        result = self.matcher.match(order, book)
        if result.fills:
            try:
                self.account.apply_fills(result.fills)
            except ValueError as exc:
                return MatchResult((), order.quantity, True, str(exc))
            self.matcher.consume(result.fills)
        return result
