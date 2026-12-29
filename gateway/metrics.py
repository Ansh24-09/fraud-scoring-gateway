"""Prometheus metrics.

With several uvicorn workers, set PROMETHEUS_MULTIPROC_DIR to an empty directory so
/metrics aggregates every worker instead of reporting whichever one answered.
"""

from prometheus_client import Counter, Gauge, Histogram

from .schemas import Decision, DecisionPath

# Fine-grained buckets: the interesting range for this service is 0.5 to 20 ms.
LAT_BUCKETS = (0.0005, 0.001, 0.002, 0.003, 0.004, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.05, 0.1, 0.5)

DECISION_LATENCY = Histogram(
    "fraud_decision_seconds", "End-to-end decision latency inside the service", buckets=LAT_BUCKETS
)
STAGE_LATENCY = Histogram("fraud_stage_seconds", "Latency of one pipeline stage", ["stage"], buckets=LAT_BUCKETS)
DECISIONS = Counter("fraud_decisions_total", "Decisions by outcome and path", ["decision", "path"])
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
LEDGER_WRITTEN = Counter("fraud_ledger_rows_total", "Rows written to the audit ledger")
LEDGER_SPILLED = Counter("fraud_ledger_spilled_total", "Rows spilled to disk instead of Postgres")
LEDGER_DROPPED = Counter("fraud_ledger_dropped_total", "Rows lost because the spill file could not be written")

# Create every series at 0. Prometheus can't see the first event of a series that appears together
# with it, so without this a rare failure would never show up in rate().
for _d in Decision:
    for _p in DecisionPath:
        DECISIONS.labels(_d.value, _p.value)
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
