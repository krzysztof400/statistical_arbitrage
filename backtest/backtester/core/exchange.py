from __future__ import annotations

from dataclasses import dataclass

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

    def submit(self, order: Order, now_ns: int) -> ExchangeResult:
        if self.rate_limiter is not None and not self.rate_limiter.allow("order", now_ns):
            return ExchangeResult(False, ret_code=10006, ret_msg="Too many visits")
        validation = self.validator.validate(order)
        if not validation.accepted:
            return ExchangeResult(False, ret_code=validation.ret_code, ret_msg=validation.ret_msg)
        book = self.books.get(order.symbol)
        if book is None:
            return ExchangeResult(False, ret_code=10001, ret_msg="unknown symbol")
        result: MatchResult = self.matcher.execute(order, book)
        if result.rejected:
            return ExchangeResult(False, result.fills, result.remaining, 10001, result.reason)
        for fill in result.fills:
            self.account.apply_fill(fill)
        return ExchangeResult(True, result.fills, result.remaining)
