"""Per-caller rate limit, so that one runaway caller can't use up a worker the others share.

Each worker has its own token buckets in memory. A shared count would need a Redis round trip per
request on the hot path, and a decision about what to do when Redis is down. The price is precision:
the limit holds per worker, so all of them together allow a caller up to WORKERS times as much. It
isn't divided by the number of workers, because a caller's few keep-alive connections may all end up
on one of them. That is fine for protection, but it isn't a quota to bill by.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable

from fastapi import HTTPException

from . import metrics


class RateLimiter:
    def __init__(
        self,
        callers: Iterable[str],
        rps: float | None,
        burst: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``rps=None`` means no limit. The default burst is one second's worth of requests."""
        self._rps = rps
        self._burst = float(burst if burst is not None else max(1, math.ceil(rps or 1)))
        self._clock = clock
        now = clock()
        self._buckets = {name: [self._burst, now] for name in callers}  # tokens, and when they were counted
        self._refused = {name: metrics.RATE_LIMITED.labels(name) for name in self._buckets}

    def check(self, caller: str) -> None:
        """Take a token, or raise a 429."""
        if self._rps is None:
            return
        bucket = self._buckets[caller]
        now = self._clock()
        tokens = min(self._burst, bucket[0] + (now - bucket[1]) * self._rps)
        bucket[1] = now
        if tokens >= 1:
            bucket[0] = tokens - 1
            return
        bucket[0] = tokens
        self._refused[caller].inc()
        wait = math.ceil((1 - tokens) / self._rps)
        raise HTTPException(429, "rate limit exceeded, slow down", headers={"Retry-After": str(max(1, wait))})
