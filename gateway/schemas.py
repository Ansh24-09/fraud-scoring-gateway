"""Request and response models for the authorization API."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

# IDs become Redis keys and '|'-separated window members, so separators, whitespace and
# control characters are refused (Postgres also rejects NUL in text).
ID_PATTERN = r"^[A-Za-z0-9._:-]+$"

# Not allowed in a caller name (auth.NAME), so the first one always ends the name, whatever the ID
# contains. Not '|', which separates the fields of a window member.
CALLER_SEPARATOR = "/"


def scoped_id(caller: str, value: str) -> str:
    """The form in which a caller's ID is stored in Redis. Callers choose IDs independently, so they can clash."""
    return f"{caller}{CALLER_SEPARATOR}{value}"


class Channel(StrEnum):
    pos = "pos"
    online = "online"


class Decision(StrEnum):
    approve = "APPROVE"
    review = "REVIEW"  # step-up auth (3-D Secure, OTP) instead of a hard decline
    decline = "DECLINE"


class DecisionPath(StrEnum):
    hard_rule = "hard_rule"  # deterministic block, model never consulted
    model = "model"  # ONNX model answered inside its budget
    rules_fallback = "rules_fallback"  # model slow/broken or breaker open
    degraded = "degraded"  # feature store unavailable, request-only rules


class AuthRequest(BaseModel):
    txn_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)
    card_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)
    merchant_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)
    amount: float = Field(gt=0, le=1_000_000, allow_inf_nan=False)
    mcc: int = Field(ge=0, le=9, description="Merchant category bucket 0-9")
    country: str = Field(min_length=2, max_length=2)
    card_country: str = Field(min_length=2, max_length=2)
    channel: Channel
    # The range (years 2000 to 2100) catches milliseconds sent as seconds. The gateway also
    # compares ts with its own clock, see Settings.max_clock_skew_s.
    ts: float = Field(ge=946_684_800, le=4_102_444_800, allow_inf_nan=False, description="Event time, unix seconds")


class AuthResponse(BaseModel):
    txn_id: str
    decision: Decision
    score: float | None
    path: DecisionPath
    reasons: list[str]
    model_version: str | None
    latency_ms: float
    replayed: bool = False
