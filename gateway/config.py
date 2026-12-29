"""Runtime configuration, read once from environment variables."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from .schemas import Mode

ROOT = Path(__file__).resolve().parent.parent


def _env_float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _env_opt_float(name: str) -> float | None:
    raw = os.getenv(name)
    return float(raw) if raw else None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    if raw not in ("true", "false", "1", "0"):
        raise ValueError(f"{name} must be true, false, 1 or 0")
    return raw in ("true", "1")


def _env_max_event_age() -> float | None:
    raw = os.getenv("MAX_EVENT_AGE_S") or "300"  # empty means the default; only "off" removes the limit
    if raw == "off":
        return None
    try:
        return float(raw)
    except ValueError:
        raise ValueError("MAX_EVENT_AGE_S must be a number of seconds, or off") from None


def _env_rate_limit() -> float | None:
    raw = os.getenv("RATE_LIMIT_RPS")
    if not raw or raw == "off":
        return None
    try:
        return float(raw)
    except ValueError:
        raise ValueError("RATE_LIMIT_RPS must be a number of requests per second, or off") from None


def _env_opt_int(name: str) -> int | None:
    raw = os.getenv(name)
    try:
        return int(raw) if raw else None
    except ValueError:
        raise ValueError(f"{name} must be a whole number") from None


# The IDs that are stored, and so must not be real card numbers (see gateway/cardnumbers.py).
CARD_NUMBER_FIELDS = ("card_id", "txn_id", "merchant_id", "idempotency_key")


def _env_card_number_fields() -> frozenset[str]:
    raw = os.getenv("CARD_NUMBER_FIELDS") or ",".join(CARD_NUMBER_FIELDS)  # empty means the default
    return frozenset() if raw == "off" else frozenset(x.strip() for x in raw.split(","))


def _env_set(name: str, default: str = "") -> frozenset[str]:
    raw = os.getenv(name, default)
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


@dataclass(frozen=True)
class Settings:
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    # Idempotency keys can live on their own Redis, so neither store can fill up the other.
    idempotency_redis_url: str | None = field(default_factory=lambda: os.getenv("IDEMPOTENCY_REDIS_URL") or None)
    postgres_dsn: str | None = field(default_factory=lambda: os.getenv("POSTGRES_DSN") or None)
    model_path: Path = field(default_factory=lambda: Path(os.getenv("MODEL_PATH", ROOT / "models" / "fraud_lgbm.onnx")))

    # "enforce": callers get the real decision. "watch": they always get APPROVE, and the real decision is
    # only recorded (see gateway/mode.py).
    gateway_mode: str = field(default_factory=lambda: os.getenv("GATEWAY_MODE", Mode.enforce.value))
    # A second model, scored off the hot path for comparison only (see gateway/challenger.py).
    challenger_model_path: Path | None = field(
        default_factory=lambda: Path(p) if (p := os.getenv("CHALLENGER_MODEL_PATH")) else None
    )

    # Who may call /v1/authorize: "name:sha256hex,..." (see gateway/auth.py, which checks it at startup).
    api_keys: str | None = field(default_factory=lambda: os.getenv("API_KEYS") or None, repr=False)
    # Turns authentication off. For local development and benchmarks only.
    allow_anonymous: bool = field(default_factory=lambda: _env_bool("ALLOW_ANONYMOUS", False))

    # Latency budgets (milliseconds). The whole decision must fit inside total_budget_ms.
    feature_budget_ms: float = field(default_factory=lambda: _env_float("FEATURE_BUDGET_MS", 4.0))
    model_budget_ms: float = field(default_factory=lambda: _env_float("MODEL_BUDGET_MS", 3.0))
    # Looser than the stage budgets: giving up here costs duplicate protection for that request.
    idempotency_budget_ms: float = field(default_factory=lambda: _env_float("IDEMPOTENCY_BUDGET_MS", 20.0))

    # Decisions one worker makes at the same time; further requests get a 503 (see gateway/admission.py).
    max_concurrent_requests: int = field(default_factory=lambda: _env_int("MAX_CONCURRENT_REQUESTS", 16))

    # Requests per second and burst for each caller, in each worker. None means no limit (see gateway/ratelimit.py).
    rate_limit_rps: float | None = field(default_factory=_env_rate_limit)
    rate_limit_burst: int | None = field(default_factory=lambda: _env_opt_int("RATE_LIMIT_BURST"))
    # Limits on request bodies (see gateway/body.py). A valid request is well under 1 kB.
    max_body_bytes: int = field(default_factory=lambda: _env_int("MAX_BODY_BYTES", 16_384))
    body_timeout_s: float = field(default_factory=lambda: _env_float("BODY_TIMEOUT_S", 5.0))
    card_number_fields: frozenset[str] = field(default_factory=_env_card_number_fields)
    # /docs, /redoc and /openapi.json, which need no key.
    enable_docs: bool = field(default_factory=lambda: _env_bool("ENABLE_DOCS", False))

    # Decision thresholds on the fraud probability. When unset, the thresholds chosen
    # at training time (stored next to the model) are used.
    decline_threshold: float | None = field(default_factory=lambda: _env_opt_float("DECLINE_THRESHOLD"))
    review_threshold: float | None = field(default_factory=lambda: _env_opt_float("REVIEW_THRESHOLD"))

    # Deterministic hard limits. These never depend on the model.
    hard_amount_limit: float = field(default_factory=lambda: _env_float("HARD_AMOUNT_LIMIT", 10_000.0))
    hard_velocity_1m: int = field(default_factory=lambda: _env_int("HARD_VELOCITY_1M", 10))
    sanctioned_countries: frozenset[str] = field(
        default_factory=lambda: _env_set("SANCTIONED_COUNTRIES", "KP,IR,SY,CU")
    )
    blocked_cards: frozenset[str] = field(default_factory=lambda: _env_set("BLOCKED_CARDS"))
    blocked_merchants: frozenset[str] = field(default_factory=lambda: _env_set("BLOCKED_MERCHANTS"))

    # Event time drives the velocity windows, so a wrong clock corrupts them. Events further
    # ahead of the server than the skew are refused, and so are events older than the age limit, because
    # back-dated events dodge velocity. None means no limit, for replaying old data.
    max_clock_skew_s: float = field(default_factory=lambda: _env_float("MAX_CLOCK_SKEW_S", 300.0))
    max_event_age_s: float | None = field(default_factory=_env_max_event_age)

    # Circuit breakers for the model and the feature store (failure-rate based).
    breaker_failure_rate: float = field(default_factory=lambda: _env_float("BREAKER_FAILURE_RATE", 0.5))
    breaker_min_calls: int = field(default_factory=lambda: _env_int("BREAKER_MIN_CALLS", 50))
    breaker_window_s: int = field(default_factory=lambda: _env_int("BREAKER_WINDOW_S", 10))
    breaker_cooldown_s: float = field(default_factory=lambda: _env_float("BREAKER_COOLDOWN_S", 2.0))

    # "inline": run ONNX on the event loop (inference is ~10 us, cheaper than any thread hop);
    #           a call over budget still counts as a breaker failure, so a slow model is cut off.
    # "thread": run on a thread pool with a hard timeout; use for heavier models.
    model_execution: str = field(default_factory=lambda: os.getenv("MODEL_EXECUTION", "inline"))
    model_threads: int = field(default_factory=lambda: _env_int("MODEL_THREADS", 4))
    idempotency_ttl_s: int = field(default_factory=lambda: _env_int("IDEMPOTENCY_TTL_S", 86_400))
    # Audit rows go here when Postgres can't take them. The directory must be writable.
    ledger_spill_path: Path = field(
        default_factory=lambda: Path(os.getenv("LEDGER_SPILL_PATH") or "ledger_spill.jsonl")
    )
    # Fault injection at startup (applies to every worker; /admin/chaos only reaches one).
    chaos_delay_ms: float = field(default_factory=lambda: _env_float("CHAOS_DELAY_MS", 0.0))
    chaos_probability: float = field(default_factory=lambda: _env_float("CHAOS_PROBABILITY", 0.0))
    admin_token: str | None = field(default_factory=lambda: os.getenv("ADMIN_TOKEN") or None)

    def __post_init__(self) -> None:
        if self.gateway_mode not in list(Mode):
            raise ValueError("GATEWAY_MODE must be enforce or watch")
        age = self.max_event_age_s
        if age is not None and not (math.isfinite(age) and age >= 0):
            raise ValueError("MAX_EVENT_AGE_S must be zero or more seconds, or off")
        if self.max_concurrent_requests < 1:
            raise ValueError("MAX_CONCURRENT_REQUESTS must be 1 or more")
        rps = self.rate_limit_rps
        if rps is not None and not (math.isfinite(rps) and rps > 0):
            raise ValueError("RATE_LIMIT_RPS must be more than 0, or off")
        if self.rate_limit_burst is not None and self.rate_limit_burst < 1:
            raise ValueError("RATE_LIMIT_BURST must be 1 or more")
        if self.max_body_bytes < 1:
            raise ValueError("MAX_BODY_BYTES must be 1 or more")
        if not (math.isfinite(self.body_timeout_s) and self.body_timeout_s > 0):
            raise ValueError("BODY_TIMEOUT_S must be more than 0")
        if not self.card_number_fields <= set(CARD_NUMBER_FIELDS):
            raise ValueError(f"CARD_NUMBER_FIELDS must be off, or a list of: {', '.join(CARD_NUMBER_FIELDS)}")


def load_settings() -> Settings:
    return Settings()
