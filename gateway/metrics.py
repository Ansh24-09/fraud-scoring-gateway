"""Prometheus metrics.

With several uvicorn workers, set PROMETHEUS_MULTIPROC_DIR to an empty directory so
/metrics aggregates every worker instead of reporting whichever one answered.
"""

import os
from pathlib import Path

from prometheus_client import Counter, Gauge, Histogram

from .schemas import Decision, DecisionPath, Mode


def forget_dead_workers() -> None:
    """Remove the "live" gauges of workers that are gone. uvicorn replaces a crashed worker without telling us."""
    directory = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    for f in Path(directory).glob("gauge_live*_*.db") if directory else ():
        try:
            os.kill(int(f.stem.rpartition("_")[2]), 0)
        except ProcessLookupError:
            f.unlink(missing_ok=True)
        except (ValueError, PermissionError):
            pass  # not a worker's file, or a running process of someone else


# Fine-grained buckets: the interesting range for this service is 0.5 to 20 ms.
LAT_BUCKETS = (0.0005, 0.001, 0.002, 0.003, 0.004, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.05, 0.1, 0.5)

DECISION_LATENCY = Histogram(
    "fraud_decision_seconds", "End-to-end decision latency inside the service", buckets=LAT_BUCKETS
)
STAGE_LATENCY = Histogram("fraud_stage_seconds", "Latency of one pipeline stage", ["stage"], buckets=LAT_BUCKETS)
DECISIONS = Counter(
    "fraud_decisions_total",
    "Real decisions by outcome and path. In watch mode they were recorded, but the caller got APPROVE",
    ["decision", "path", "mode"],
)
GATEWAY_MODE = Gauge("fraud_gateway_mode", "1 for the mode in use", ["mode"], multiprocess_mode="livemax")
FALLBACKS = Counter("fraud_fallbacks_total", "Times the model was bypassed", ["reason"])
BREAKER_STATE = Gauge("fraud_breaker_state", "0 closed, 1 half-open, 2 open", ["breaker"], multiprocess_mode="livemax")
IDEMPOTENT_REPLAYS = Counter("fraud_idempotent_replays_total", "Retries answered from the idempotency store")
IDEMPOTENCY_SKIPPED = Counter(
    "fraud_idempotency_skipped_total", "Requests decided without duplicate protection", ["reason"]
)
AUTH_FAILURES = Counter("fraud_auth_failures_total", "Requests refused for lack of a valid API key", ["reason"])
CALLER_REQUESTS = Counter("fraud_caller_requests_total", "Authenticated requests by configured caller name", ["caller"])
SHED = Counter("fraud_shed_total", "Requests refused because the worker was at its concurrency limit")
RATE_LIMITED = Counter("fraud_rate_limited_total", "Requests refused because the caller sent too many", ["caller"])
BODY_REFUSED = Counter("fraud_body_refused_total", "Requests refused for a body that is too large or slow", ["reason"])
CARD_NUMBERS_REFUSED = Counter(
    "fraud_card_numbers_refused_total", "IDs refused because they look like a real card number", ["caller", "field"]
)
LEDGER_WRITTEN = Counter("fraud_ledger_rows_total", "Rows added to the audit ledger, not counting repeats")
LEDGER_SPILLED = Counter("fraud_ledger_spilled_total", "Rows spilled to disk instead of Postgres")
LEDGER_DROPPED = Counter("fraud_ledger_dropped_total", "Rows lost because the spill file could not be written")

# Create every series at 0. Prometheus can't see the first event of a series that appears together
# with it, so without this a rare failure would never show up in rate().
for _d in Decision:
    for _p in DecisionPath:
        for _m in Mode:
            DECISIONS.labels(_d.value, _p.value, _m.value)
for _r in (
    "feature_breaker_open",
    "feature_timeout",
    "feature_error",
    "no_model",
    "model_breaker_open",
    "model_over_budget",
    "model_timeout",
    "model_error",
):
    FALLBACKS.labels(_r)
for _r in ("breaker_open", "timeout", "error", "not_stored"):
    IDEMPOTENCY_SKIPPED.labels(_r)
for _r in ("too_large", "too_slow"):
    BODY_REFUSED.labels(_r)

# Challenger model (gateway/challenger.py)
CHALLENGER_UP = Gauge(
    "fraud_challenger_up", "1 if the configured challenger model is loaded", ["file"], multiprocess_mode="livemin"
)
CHALLENGER_SCORED = Counter("fraud_challenger_scored_total", "Transactions scored by the challenger model")
CHALLENGER_STORED = Counter("fraud_challenger_stored_total", "Challenger scores written to Postgres")
CHALLENGER_DROPPED = Counter(
    "fraud_challenger_dropped_total", "Transactions without a stored challenger score", ["reason"]
)
CHALLENGER_COMPARISONS = Counter(
    "fraud_challenger_comparisons_total", "Decisions of the live and the challenger model", ["live", "challenger"]
)
for _r in ("queue_full", "error", "not_stored", "shutdown"):
    CHALLENGER_DROPPED.labels(_r)
for _d in Decision:
    for _c in Decision:
        CHALLENGER_COMPARISONS.labels(_d.value, _c.value)
