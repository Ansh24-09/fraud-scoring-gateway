"""Idempotency keys backed by Redis.

A payment network retries on timeouts, so the same authorization can arrive
twice. The first request claims the key with SET NX. A retry either gets the
stored decision back (same answer, nothing re-scored, velocity not re-counted)
or, if the first one is still in flight, a 409 so the client retries later.
"""

from __future__ import annotations

import hashlib
import json

PENDING = "__pending__"


class IdempotencyConflict(Exception):
    """Same key, different request body: a client bug that must never be approved."""


class InFlight(Exception):
    pass


class IdempotencyStore:
    def __init__(self, redis_client, ttl_s: int = 86_400, pending_ttl_s: int = 30) -> None:
        self._r = redis_client
        self._ttl = ttl_s
        self._pending_ttl = pending_ttl_s

    @staticmethod
    def fingerprint(body: dict) -> str:
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]

    async def claim(self, key: str, fp: str) -> dict | None:
        """Return None if this caller owns the key, or the stored response for a replay."""
        k = f"idem:{key}"
        claimed = await self._r.set(k, json.dumps({"s": PENDING, "fp": fp}), nx=True, ex=self._pending_ttl)
        if claimed:
            return None
        raw = await self._r.get(k)
        if raw is None:  # expired between SET and GET; extremely rare, treat as in flight
            raise InFlight
        stored = json.loads(raw)
        if stored["fp"] != fp:
            raise IdempotencyConflict
        if stored["s"] == PENDING:
            raise InFlight
        return stored["s"]

    async def complete(self, key: str, fp: str, response: dict) -> None:
        await self._r.set(f"idem:{key}", json.dumps({"s": response, "fp": fp}), ex=self._ttl)

    async def release(self, key: str) -> None:
        await self._r.delete(f"idem:{key}")
