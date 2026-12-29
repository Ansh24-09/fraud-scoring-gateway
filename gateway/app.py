"""FastAPI entry point."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from . import metrics
from .admission import Admission
from .auth import AdminRoute, AuthenticatedRoute, Authenticator
from .body import BodyGuard
from .breaker import CircuitBreaker
from .cardnumbers import refuse_card_numbers
from .challenger import Challenger
from .config import Settings, load_settings
from .features import RedisFeatureStore
from .idempotency import IdempotencyConflict, IdempotencyGate, IdempotencyStore, InFlight
from .ledger import MemoryLedger, PostgresLedger
from .mode import announce, answer
from .pipeline import Pipeline, breaker_gauge
from .ratelimit import RateLimiter
from .schemas import AuthRequest, AuthResponse
from .scorer import OnnxScorer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("gateway")


WARM_CONNECTIONS = 4  # per pool and worker


async def warm_up(r: aioredis.Redis, idem_r: aioredis.Redis, store: RedisFeatureStore) -> None:
    """Connect before the first request, because connecting can take longer than the feature budget.

    Redis may be down, so this is best effort and never blocks startup for long.
    """
    pools = [r] if idem_r is r else [r, idem_r]
    try:
        async with asyncio.timeout(1.0):
            await asyncio.gather(*(p.ping() for p in pools for _ in range(WARM_CONNECTIONS)))
            await store.load_script()
    except (TimeoutError, RedisError, OSError) as e:
        log.warning("Redis is not ready, starting without it: %r", e)


class Chaos(BaseModel):
    delay_ms: float = Field(ge=0, le=1000)
    probability: float = Field(ge=0, le=1)


def build_app(settings: Settings | None = None) -> FastAPI:
    s = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        metrics.forget_dead_workers()
        # First, so that a gateway with bad authentication settings stops before it opens anything.
        app.state.auth = Authenticator(s.api_keys, s.allow_anonymous)
        app.state.admin_token = s.admin_token
        app.state.rate_limiter = RateLimiter(app.state.auth.callers, s.rate_limit_rps, s.rate_limit_burst)
        app.state.body_guard = BodyGuard(s.max_body_bytes, s.body_timeout_s)
        app.state.admission = Admission(s.max_concurrent_requests)
        announce(s.gateway_mode)
        r = aioredis.from_url(s.redis_url, decode_responses=True, max_connections=256)
        idem_r = r
        if s.idempotency_redis_url:
            idem_r = aioredis.from_url(s.idempotency_redis_url, decode_responses=True, max_connections=256)
        scorer = None
        if s.model_path.exists():
            scorer = OnnxScorer(s.model_path, threads=s.model_threads)
            scorer.warmup()
            scorer.chaos_delay_ms, scorer.chaos_probability = s.chaos_delay_ms, s.chaos_probability
            log.info("loaded model %s", scorer.version)
        else:
            log.warning("no model at %s: every decision will use the rules fallback", s.model_path)
        ledger = (
            PostgresLedger(s.postgres_dsn, spill=s.ledger_spill_path)
            if s.postgres_dsn
            else MemoryLedger(spill=s.ledger_spill_path)
        )
        await ledger.start()
        app.state.redis = r
        breaker = CircuitBreaker(
            "idempotency",
            failure_rate=s.breaker_failure_rate,
            min_calls=s.breaker_min_calls,
            window_s=s.breaker_window_s,
            cooldown_s=s.breaker_cooldown_s,
            on_change=breaker_gauge,
        )
        metrics.BREAKER_STATE.labels(breaker.name).set(0)
        app.state.idem = IdempotencyGate(
            IdempotencyStore(idem_r, ttl_s=s.idempotency_ttl_s), breaker, s.idempotency_budget_ms
        )
        store = RedisFeatureStore(r, trim_slack_s=s.max_clock_skew_s, live=s.max_event_age_s is not None)
        challenger = Challenger(s.challenger_model_path, s.postgres_dsn) if s.challenger_model_path else None
        if challenger:
            challenger.start()
        app.state.pipeline = Pipeline(s, store, scorer, ledger, challenger)
        p: Pipeline = app.state.pipeline
        log.info("thresholds: decline %s, review %s", p.decline_threshold, p.review_threshold)
        await warm_up(r, idem_r, store)
        yield
        await ledger.close()
        if challenger:
            await challenger.close()
        if scorer:
            scorer.close()
        await r.aclose()
        if idem_r is not r:
            await idem_r.aclose()

    docs = {} if s.enable_docs else {"openapi_url": None, "docs_url": None, "redoc_url": None}
    app = FastAPI(title="Adaptive fraud-scoring gateway", version="1.0.0", lifespan=lifespan, **docs)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError):
        # The default handler echoes the input, which crashes on NaN and Infinity (not valid JSON).
        errors = [{"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    protected = APIRouter(route_class=AuthenticatedRoute)

    @protected.post("/v1/authorize", response_model=AuthResponse, response_model_exclude_unset=True)
    async def authorize(
        req: AuthRequest, request: Request, idempotency_key: str | None = Header(default=None, max_length=255)
    ):
        caller: str = request.state.caller  # set by AuthenticatedRoute
        refuse_card_numbers(req, idempotency_key, s.card_number_fields, caller)
        with request.app.state.admission:
            now = time.time()
            if req.ts > now + s.max_clock_skew_s:
                raise HTTPException(422, "ts is in the future")
            idem: IdempotencyGate = request.app.state.idem
            fp = IdempotencyStore.fingerprint(req.model_dump(mode="json"))
            try:
                prior, owned = await idem.claim(caller, req.txn_id, fp, idempotency_key)
            except IdempotencyConflict:
                raise HTTPException(422, "txn_id or idempotency key reused with a different request body") from None
            except InFlight:
                raise HTTPException(409, "this transaction is still in flight") from None
            if prior is not None:
                metrics.IDEMPOTENT_REPLAYS.inc()
                return {**answer(prior, s.gateway_mode), "replayed": True}
            # After the replay lookup, so that a late retry still gets its original decision.
            if s.max_event_age_s is not None and req.ts < now - s.max_event_age_s:
                if owned:
                    await idem.release(caller, req.txn_id)
                raise HTTPException(422, "ts is too old")
            try:
                resp = await request.app.state.pipeline.decide(req, caller)
            except BaseException:
                if owned:
                    await idem.release(caller, req.txn_id)
                raise
            if owned:
                await idem.complete(caller, req.txn_id, fp, resp)
            return resp

    app.include_router(protected)

    admin = APIRouter(route_class=AdminRoute)

    @app.get("/healthz")
    async def healthz():
        # Public, so it only says that this worker answers. /admin/status has the details.
        return {"status": "ok"}

    @admin.get("/admin/status")
    async def status(request: Request):
        """The state of the worker that answers. The breakers of all workers are in /metrics."""
        p: Pipeline = request.app.state.pipeline
        return {
            "mode": s.gateway_mode,
            "model": p.scorer.version if p.scorer else None,
            "model_breaker": p.model_breaker.state.name,
            "feature_breaker": p.feature_breaker.state.name,
            "idempotency_breaker": request.app.state.idem.breaker.state.name,
            "thresholds": {"decline": p.decline_threshold, "review": p.review_threshold},
        }

    @app.get("/metrics")
    async def prom():
        if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @admin.post("/admin/chaos")
    async def chaos(body: Chaos, request: Request):
        """Inject model latency to demonstrate the timeout budget and the breaker."""
        scorer = request.app.state.pipeline.scorer
        if scorer is None:
            raise HTTPException(409, "no model loaded")
        scorer.chaos_delay_ms, scorer.chaos_probability = body.delay_ms, body.probability
        return body

    app.include_router(admin)
    return app


app = build_app()
