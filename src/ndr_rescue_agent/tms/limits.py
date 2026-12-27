"""Per-API-key rate limiting and circuit breaking for the TMS client.

State is keyed by a hash of the API key and shared process-wide, so clients built per request
(eval hooks) still share one bucket per key. All state is touched only from the event loop with no
awaits between check and update, so no lock is needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class CircuitOpenError(Exception):
    """Raised without any network call while the breaker is open."""


class TokenBucket:
    """Token bucket sized so that, over any 60s window, at most burst + rate_per_min calls pass.

    With the default rate of 24/min the burst is 6, so the worst case is 30 per minute, which is the
    TMS ceiling. Low-priority callers (the poller) wait until a reserve of tokens is available so
    write-backs and customer-blocking reads are never starved.
    """

    def __init__(self, rate_per_min: int, burst: int | None = None, clock: Clock = time.monotonic, sleep: Sleep = asyncio.sleep) -> None:
        if rate_per_min < 1:
            raise ValueError("rate_per_min must be >= 1")
        self.rate_per_sec = rate_per_min / 60.0
        self.burst = burst if burst is not None else max(1, rate_per_min // 4)
        self._clock = clock
        self._sleep = sleep
        self.tokens = float(self.burst)
        self._last = clock()
        self._blocked_until = 0.0

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(float(self.burst), self.tokens + (now - self._last) * self.rate_per_sec)
        self._last = now

    async def acquire(self, low_priority: bool = False) -> None:
        need = max(1.0, self.burst / 2) if low_priority else 1.0
        while True:
            self._refill()
            now = self._clock()
            if now < self._blocked_until:
                await self._sleep(self._blocked_until - now)
                continue
            if self.tokens >= need:
                self.tokens -= 1.0
                return
            await self._sleep((need - self.tokens) / self.rate_per_sec)

    def penalize(self, seconds: float) -> None:
        """After a 429: honour Retry-After, then start from an empty bucket."""
        self._refill()
        self.tokens = 0.0
        self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, seconds))


class CircuitBreaker:
    """Opens after `threshold` consecutive failed attempts; stays open for `open_seconds`."""

    def __init__(self, threshold: int = 5, open_seconds: float = 30.0, clock: Clock = time.monotonic) -> None:
        self.threshold = threshold
        self.open_seconds = open_seconds
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0

    @property
    def is_open(self) -> bool:
        return self._clock() < self._open_until

    def check(self) -> None:
        if self.is_open:
            raise CircuitOpenError("TMS circuit open")

    def record_success(self) -> None:
        self._failures = 0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._open_until = self._clock() + self.open_seconds
            self._failures = 0


@dataclass
class KeyState:
    bucket: TokenBucket
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)


_REGISTRY: dict[str, KeyState] = {}


def key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def get_key_state(api_key: str, rate_per_min: int, burst: int | None = None) -> KeyState:
    fp = key_fingerprint(api_key)
    state = _REGISTRY.get(fp)
    if state is None:
        state = _REGISTRY[fp] = KeyState(bucket=TokenBucket(rate_per_min, burst))
    return state


def reset_registry() -> None:
    """Test helper."""
    _REGISTRY.clear()
