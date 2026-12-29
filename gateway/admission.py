"""Overload protection: a cap on the decisions one worker makes at the same time.

Past its capacity a worker doesn't fail, it queues, and every request then waits for seconds.
Refusing the extra ones at once keeps the rest fast and tells callers to retry.
"""

from __future__ import annotations

from fastapi import HTTPException

from . import metrics


class Admission:
    """``check`` before the body is read, because parsing costs time too, then ``with`` around the decision.

    The slot is taken only once the body has arrived, so slow uploads can't use up the slots.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._active = 0

    def check(self) -> None:
        if self._active >= self._limit:
            metrics.SHED.inc()
            # 503 rather than 429: the gateway is busy, the caller did nothing wrong.
            raise HTTPException(503, "overloaded, try again", headers={"Retry-After": "1"})

    def __enter__(self) -> None:
        self.check()
        self._active += 1

    def __exit__(self, *_) -> None:
        self._active -= 1
