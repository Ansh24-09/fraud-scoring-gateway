"""FastAPI entry point."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess
from pydantic import BaseModel, Field

from . import metrics
from .config import Settings, load_settings
from .features import RedisFeatureStore
from .idempotency import IdempotencyConflict, IdempotencyStore, InFlight
from .ledger import MemoryLedger, PostgresLedger
from .pipeline import Pipeline
from .schemas import AuthRequest, AuthResponse
from .scorer import OnnxScorer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("gateway")


class Chaos(BaseModel):
    delay_ms: float = Field(ge=0, le=1000)
    probability: float = Field(ge=0, le=1)


def build_app(settings: Settings | None = None) -> FastAPI:
    s = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        r = aioredis.from_url(s.redis_url, decode_responses=True, max_connections=256)
        scorer = None
        if s.model_path.exists():
            scorer = OnnxScorer(s.model_path, threads=s.model_threads)
            scorer.warmup()
            scorer.chaos_delay_ms, scorer.chaos_probability = s.chaos_delay_ms, s.chaos_probability
            log.info("loaded model %s", scorer.version)
        else:
            log.warning("no model at %s: every decision will use the rules fallback", s.model_path)
        ledger = PostgresLedger(s.postgres_dsn) if s.postgres_dsn else MemoryLedger()
        await ledger.start()
        app.state.redis = r
        app.state.idem = IdempotencyStore(r, ttl_s=s.idempotency_ttl_s)
        app.state.pipeline = Pipeline(s, RedisFeatureStore(r), scorer, ledger)
        yield
        await ledger.close()
        if scorer:
            scorer.close()
        await r.aclose()

    app = FastAPI(title="Adaptive fraud-scoring gateway", version="1.0.0", lifespan=lifespan)

    @app.post("/v1/authorize", response_model=AuthResponse)
    async def authorize(req: AuthRequest, request: Request, idempotency_key: str | None = Header(default=None)):
        key = idempotency_key or req.txn_id
        idem: IdempotencyStore = request.app.state.idem
        fp = idem.fingerprint(req.model_dump(mode="json"))
        try:
            prior = await idem.claim(key, fp)
        except IdempotencyConflict:
            raise HTTPException(422, "idempotency key reused with a different request body") from None
        except InFlight:
            raise HTTPException(409, "a request with this idempotency key is still in flight") from None
        if prior is not None:
            metrics.IDEMPOTENT_REPLAYS.inc()
            return {**prior, "replayed": True}
        try:
            resp = await request.app.state.pipeline.decide(req)
        except BaseException:
            await idem.release(key)
            raise
        await idem.complete(key, fp, resp)
        return resp

    @app.get("/healthz")
    async def healthz(request: Request):
        p: Pipeline = request.app.state.pipeline
        return {
            "model": p.scorer.version if p.scorer else None,
            "model_breaker": p.model_breaker.state.name,
            "feature_breaker": p.feature_breaker.state.name,
            "thresholds": {"decline": p.decline_threshold, "review": p.review_threshold},
        }

    @app.get("/metrics")
    async def prom():
        if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/admin/chaos")
    async def chaos(body: Chaos, request: Request, x_admin_token: str | None = Header(default=None)):
        """Inject model latency to demonstrate the timeout budget and the breaker."""
        if not s.admin_token or x_admin_token != s.admin_token:
            raise HTTPException(403, "admin token required")
        scorer = request.app.state.pipeline.scorer
        if scorer is None:
            raise HTTPException(409, "no model loaded")
        scorer.chaos_delay_ms, scorer.chaos_probability = body.delay_ms, body.probability
        return body

    return app


app = build_app()
