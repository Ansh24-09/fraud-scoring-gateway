"""The decision pipeline, independent of the web framework.

request
  -> hard checks on the request (blocklists, sanctions, amount cap)   deterministic
  -> velocity features from Redis           budget: FEATURE_BUDGET_MS, breaker
  -> hard velocity cap                                                deterministic
  -> ONNX model                             budget: MODEL_BUDGET_MS,   breaker
       \\-> on timeout / error / open breaker: rules score
  -> thresholds -> APPROVE / REVIEW / DECLINE
  -> audit ledger (async, off the hot path), challenger model if there is one (likewise)
  -> answer: the decision, or APPROVE in watch mode
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

import numpy as np
from redis.exceptions import RedisError

from . import metrics
from .breaker import CircuitBreaker, State
from .challenger import Challenger
from .config import Settings
from .features import FEATURE_NAMES, Event, RedisFeatureStore, request_only_row
from .ledger import Ledger
from .mode import answer
from .rules import hard_checks, rule_score
from .schemas import AuthRequest, Decision, DecisionPath, scoped_id
from .scorer import ModelOverBudget, ModelTimeout, OnnxScorer, live_thresholds
from .scorer import decide as apply_thresholds

log = logging.getLogger("pipeline")

# Operating points for the rules-only scorer (logistic of rule points: 6 pts ~ 0.88, 4 pts = 0.5).
RULE_DECLINE = 0.88
RULE_REVIEW = 0.50


def breaker_gauge(name: str, st: State) -> None:
    metrics.BREAKER_STATE.labels(name).set(int(st))
    log.warning("breaker %s -> %s", name, st.name)


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        store: RedisFeatureStore,
        scorer: OnnxScorer | None,
        ledger: Ledger,
        challenger: Challenger | None = None,
    ):
        self.s = settings
        self.store = store
        self.scorer = scorer
        self.ledger = ledger
        self.challenger = challenger
        kw = dict(
            failure_rate=settings.breaker_failure_rate,
            min_calls=settings.breaker_min_calls,
            window_s=settings.breaker_window_s,
            cooldown_s=settings.breaker_cooldown_s,
            on_change=breaker_gauge,
        )
        self.model_breaker = CircuitBreaker("model", **kw)
        self.feature_breaker = CircuitBreaker("features", **kw)
        self._feature_calls: set[asyncio.Task] = set()  # the event loop keeps only weak references
        for b in (self.model_breaker, self.feature_breaker):
            metrics.BREAKER_STATE.labels(b.name).set(0)

        self.review_threshold, self.decline_threshold = live_thresholds(
            scorer.meta if scorer else {}, settings.review_threshold, settings.decline_threshold
        )

    def _feature_call_done(self, task: asyncio.Task) -> None:
        self._feature_calls.discard(task)
        if not task.cancelled():
            task.exception()  # mark as seen: nobody awaits a call that came in late

    async def _row_within_budget(self, ev: Event) -> np.ndarray:
        """Like wait_for, but a late call is left to finish instead of being cancelled.

        Cancelling would make redis-py drop the connection. Opening a new one can take longer
        than the whole budget, so one slow reply would make the following requests late too.
        """
        # Eager start sends the command right away instead of on the next turn of the event loop.
        task = asyncio.Task(self.store.row(ev), loop=asyncio.get_running_loop(), eager_start=True)
        if not task.done():
            self._feature_calls.add(task)
            task.add_done_callback(self._feature_call_done)
            await asyncio.wait({task}, timeout=self.s.feature_budget_ms / 1000.0)
            # If the event loop itself was busy, the reply may already be here, waiting to be
            # read. A few turns of the loop pick it up; they cost nothing if Redis is slow.
            for _ in range(5):
                if task.done():
                    break
                await asyncio.sleep(0)
            else:
                raise TimeoutError
        return task.result()

    async def _features(self, ev: Event) -> tuple[np.ndarray, bool]:
        """Returns (row, ok). ok=False means velocity features are missing."""
        if not self.feature_breaker.allow():
            metrics.FALLBACKS.labels("feature_breaker_open").inc()
            return request_only_row(ev), False
        t = time.perf_counter()
        try:
            row = await self._row_within_budget(ev)
        except (TimeoutError, RedisError, OSError) as e:
            self.feature_breaker.record_failure()
            metrics.FALLBACKS.labels("feature_timeout" if isinstance(e, TimeoutError) else "feature_error").inc()
            return request_only_row(ev), False
        except Exception:
            log.exception("feature store error")
            self.feature_breaker.record_failure()
            metrics.FALLBACKS.labels("feature_error").inc()
            return request_only_row(ev), False
        except BaseException:  # cancelled: no verdict on Redis, but give the probe slot back
            self.feature_breaker.release()
            raise
        self.feature_breaker.record_success()
        metrics.STAGE_LATENCY.labels("features").observe(time.perf_counter() - t)
        return row, True

    async def _model(self, row: np.ndarray) -> float | None:
        if self.scorer is None:
            metrics.FALLBACKS.labels("no_model").inc()
            return None
        if not self.model_breaker.allow():
            metrics.FALLBACKS.labels("model_breaker_open").inc()
            return None
        t = time.perf_counter()
        try:
            if self.s.model_execution == "thread":
                p = await self.scorer.score(row, self.s.model_budget_ms)
            else:
                p = self.scorer.score_inline(row, self.s.model_budget_ms)
        except ModelOverBudget as e:
            # The answer exists, so use it, but count the overrun: if the model keeps
            # running slow the breaker opens and later requests skip it entirely.
            self.model_breaker.record_failure()
            metrics.FALLBACKS.labels("model_over_budget").inc()
            metrics.STAGE_LATENCY.labels("model").observe(time.perf_counter() - t)
            return e.score
        except ModelTimeout:
            self.model_breaker.record_failure()
            metrics.FALLBACKS.labels("model_timeout").inc()
            return None
        except Exception:
            log.exception("model error")
            self.model_breaker.record_failure()
            metrics.FALLBACKS.labels("model_error").inc()
            return None
        except BaseException:
            self.model_breaker.release()
            raise
        self.model_breaker.record_success()
        metrics.STAGE_LATENCY.labels("model").observe(time.perf_counter() - t)
        return p

    async def decide(self, req: AuthRequest, caller: str) -> dict:
        t0 = time.perf_counter()
        ev = Event(
            # Scoped, or the same ID from two callers on one card would count as one transaction.
            # The card and merchant windows are shared: fraud on a card shows up across callers.
            txn_id=scoped_id(caller, req.txn_id),
            card_id=req.card_id,
            merchant_id=req.merchant_id,
            amount=req.amount,
            mcc=req.mcc,
            country=req.country.upper(),
            card_country=req.card_country.upper(),
            channel=req.channel.value,
            # The caller's clock would let it hide: each transaction dated just before the last one sees
            # no history. So it only counts when old data is replayed, which needs MAX_EVENT_AGE_S=off.
            ts=req.ts if self.s.max_event_age_s is None else time.time(),
        )
        score: float | None = None
        row: np.ndarray | None = None

        hard = hard_checks(ev, None, self.s)
        if hard:
            decision, path, reasons = Decision.decline, DecisionPath.hard_rule, hard
        else:
            row, features_ok = await self._features(ev)
            hard = hard_checks(ev, row, self.s)
            if hard:
                decision, path, reasons = Decision.decline, DecisionPath.hard_rule, hard
            else:
                p = await self._model(row) if features_ok else None
                rs, hits = rule_score(row)
                if p is not None:
                    score, path = p, DecisionPath.model
                    decline_t, review_t = self.decline_threshold, self.review_threshold
                else:
                    score = rs
                    path = DecisionPath.rules_fallback if features_ok else DecisionPath.degraded
                    decline_t, review_t = RULE_DECLINE, RULE_REVIEW
                decision = apply_thresholds(score, review_t, decline_t)
                reasons = hits  # rule hits double as human-readable reason codes

        latency_ms = (time.perf_counter() - t0) * 1000.0
        metrics.DECISION_LATENCY.observe(latency_ms / 1000.0)
        metrics.DECISIONS.labels(decision.value, path.value, self.s.gateway_mode).inc()

        model_version = self.scorer.version if (self.scorer and path == DecisionPath.model) else None
        resp = {
            "txn_id": req.txn_id,
            "decision": decision.value,
            "score": None if score is None else round(float(score), 6),
            "path": path.value,
            "reasons": reasons,
            "model_version": model_version,
            "latency_ms": round(latency_ms, 3),
            "replayed": False,
        }
        decision_id = str(uuid.uuid4())
        self.ledger.record(
            {
                **resp,
                "decision_id": decision_id,
                "mode": self.s.gateway_mode,
                "caller": caller,
                "card_id": ev.card_id,
                "merchant_id": ev.merchant_id,
                "amount": ev.amount,
                "ts": req.ts,
                "features": None
                if row is None
                else {n: (None if np.isnan(v) else float(v)) for n, v in zip(FEATURE_NAMES, row, strict=False)},
            }
        )
        if self.challenger and path in (DecisionPath.model, DecisionPath.rules_fallback):
            self.challenger.offer(decision_id, row, decision.value, path == DecisionPath.model)
        return answer(resp, self.s.gateway_mode)
