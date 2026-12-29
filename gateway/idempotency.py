"""Idempotency backed by Redis.

A payment network retries on timeouts, so the same authorization can arrive
twice. The first request claims its ``txn_id`` with SET NX. A retry either gets
the stored decision back (same answer, nothing re-scored, velocity not
re-counted) or, if the first one is still in flight, a 409 so the client
retries later.

The claim is always on ``txn_id``. An ``Idempotency-Key`` header is an extra
check that one key is not used for two different requests; it can't be used to
get a transaction scored again.

Both are scoped by caller (``schemas.scoped_id``), so callers can't use up, probe or
replay each other's IDs. Keys stored before callers were part of them are not looked up:
that would cost a round trip and could hand one caller another's decision. So a retry
that spans that upgrade is scored again.

``IdempotencyGate`` makes this fail soft. When Redis is slow or down, requests
are decided without duplicate protection instead of being refused.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from redis.exceptions import RedisError

from . import metrics
from .breaker import CircuitBreaker
from .schemas import scoped_id

log = logging.getLogger("idempotency")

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
    def _txn_key(caller: str, txn_id: str) -> str:
        return f"idem:txn:{scoped_id(caller, txn_id)}"

    @staticmethod
    def fingerprint(body: dict) -> str:
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]

    async def claim(self, caller: str, txn_id: str, fp: str, header_key: str | None = None) -> dict | None:
        """Return None if this request owns the transaction, or the stored response for a replay."""
        if header_key is not None and header_key != txn_id:
            k = f"idem:key:{scoped_id(caller, header_key)}"
            if not await self._r.set(k, fp, nx=True, ex=self._ttl):
                if await self._r.get(k) not in (fp, None):
                    raise IdempotencyConflict
        k = self._txn_key(caller, txn_id)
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

    async def complete(self, caller: str, txn_id: str, fp: str, response: dict) -> None:
        await self._r.set(self._txn_key(caller, txn_id), json.dumps({"s": response, "fp": fp}), ex=self._ttl)

    async def release(self, caller: str, txn_id: str) -> None:
        await self._r.delete(self._txn_key(caller, txn_id))


class IdempotencyGate:
    """Latency budget and breaker around the store. Redis trouble never fails a request."""

    def __init__(self, store: IdempotencyStore, breaker: CircuitBreaker, budget_ms: float) -> None:
        self.store = store
        self.breaker = breaker
        self._budget = budget_ms / 1000.0

    async def claim(self, caller: str, txn_id: str, fp: str, header_key: str | None = None) -> tuple[dict | None, bool]:
        """Returns (stored response, owned). (None, False) means: decide, but unprotected."""
        if not self.breaker.allow():
            metrics.IDEMPOTENCY_SKIPPED.labels("breaker_open").inc()
            return None, False
        try:
            prior = await asyncio.wait_for(self.store.claim(caller, txn_id, fp, header_key), self._budget)
        except (IdempotencyConflict, InFlight):
            self.breaker.record_success()  # Redis answered
            raise
        except (TimeoutError, RedisError, OSError) as e:
            self.breaker.record_failure()
            metrics.IDEMPOTENCY_SKIPPED.labels("timeout" if isinstance(e, TimeoutError) else "error").inc()
            return None, False
        except BaseException:
            self.breaker.release()
            raise
        self.breaker.record_success()
        return prior, prior is None

    async def complete(self, caller: str, txn_id: str, fp: str, response: dict) -> None:
        """Best effort: the decision is already made and audited, so it is returned either way.

        If this fails, retries get a 409 until the pending claim expires and are then scored again.
        """
        try:
            await asyncio.wait_for(self.store.complete(caller, txn_id, fp, response), self._budget)
        except (TimeoutError, RedisError, OSError) as e:
            metrics.IDEMPOTENCY_SKIPPED.labels("not_stored").inc()
            log.warning("could not store a decision for replay: %r", e)

    async def release(self, caller: str, txn_id: str) -> None:
        try:
            await asyncio.wait_for(self.store.release(caller, txn_id), self._budget)
        except (TimeoutError, RedisError, OSError) as e:
            log.warning("could not release a claim, it expires by itself: %r", e)
