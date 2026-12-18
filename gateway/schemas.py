"""Request and response models for the authorization API."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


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
    txn_id: str = Field(min_length=1, max_length=64)
    card_id: str = Field(min_length=1, max_length=64)
    merchant_id: str = Field(min_length=1, max_length=64)
    amount: float = Field(gt=0, le=1_000_000)
    mcc: int = Field(ge=0, le=9, description="Merchant category bucket 0-9")
    country: str = Field(min_length=2, max_length=2)
    card_country: str = Field(min_length=2, max_length=2)
    channel: Channel
    ts: float = Field(description="Event time, unix seconds")


class AuthResponse(BaseModel):
    txn_id: str
    decision: Decision
    score: float | None
    path: DecisionPath
    reasons: list[str]
    model_version: str | None
    latency_ms: float
    replayed: bool = False
