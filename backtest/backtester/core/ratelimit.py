from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class TokenBucket:
    capacity: int
    refill_per_ns: float
    tokens: float | None = None
    last_ns: int = 0

    def __post_init__(self) -> None:
        if self.capacity <= 0 or self.refill_per_ns < 0:
            raise ValueError("token bucket capacity must be positive and refill non-negative")
        if self.tokens is None:
            self.tokens = float(self.capacity)

    def consume(self, now_ns: int, amount: int = 1) -> bool:
        if now_ns < self.last_ns:
            raise ValueError("token bucket time cannot move backwards")
        self.tokens = min(self.capacity, (self.tokens or 0.0) + (now_ns - self.last_ns) * self.refill_per_ns)
        self.last_ns = now_ns
        if self.tokens < amount:
            return False
        self.tokens -= amount
        return True


class RateLimiter:
    def __init__(self, buckets: dict[str, TokenBucket]) -> None:
        self.buckets = buckets

    def allow(self, category: str, now_ns: int, amount: int = 1) -> bool:
        try:
            bucket = self.buckets[category]
        except KeyError as exc:
            raise KeyError(f"no configured rate limit for {category}") from exc
        return bucket.consume(now_ns, amount)
