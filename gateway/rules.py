"""Deterministic rules.

Two jobs, kept separate on purpose:

* ``hard_checks`` are policy. Blocklists, sanctions, the absolute amount cap and
  an extreme velocity cap decline the transaction before the model is consulted,
  and the model can never override them.
* ``rule_score`` is the fallback scorer used when the model is slow or the
  circuit breaker is open. Training also uses it as the rules-only baseline the
  model is compared against.
"""

from __future__ import annotations

import math

import numpy as np

from .config import Settings
from .features import IDX, Event

HIGH_RISK_MCC = frozenset({7, 8, 9})  # electronics, gift cards / crypto, travel


def hard_checks(ev: Event, row: np.ndarray | None, s: Settings) -> list[str]:
    reasons: list[str] = []
    if ev.card_id in s.blocked_cards:
        reasons.append("card_blocklisted")
    if ev.merchant_id in s.blocked_merchants:
        reasons.append("merchant_blocklisted")
    if ev.country in s.sanctioned_countries:
        reasons.append("sanctioned_country")
    if ev.amount > s.hard_amount_limit:
        reasons.append("amount_over_hard_limit")
    if row is not None:
        cnt_1m = row[IDX["card_cnt_1m"]]
        if not math.isnan(cnt_1m) and cnt_1m + 1 >= s.hard_velocity_1m:
            reasons.append("velocity_hard_limit")
    return reasons


def _ok(x: float) -> bool:
    return not math.isnan(x)


def rule_score(row: np.ndarray) -> tuple[float, list[str]]:
    """Additive rules turned into a 0-1 score. NaN features (store down) are skipped."""
    pts = 0.0
    hits: list[str] = []
    amount = float(row[IDX["amount"]])
    online = row[IDX["is_online"]] == 1.0
    foreign = row[IDX["is_foreign"]] == 1.0
    mcc = int(row[IDX["mcc"]])
    hour = int(row[IDX["hour_utc"]])

    def hit(name: str, p: float) -> None:
        nonlocal pts
        pts += p
        hits.append(name)

    if amount > 2_000:
        hit("large_amount", 2.0)
    elif amount > 800:
        hit("elevated_amount", 1.0)
    if foreign:
        hit("foreign_country", 1.0)
        if amount > 500:
            hit("foreign_large_amount", 1.0)
    if mcc in HIGH_RISK_MCC and online:
        hit("high_risk_mcc_online", 1.0)
    if 1 <= hour <= 5:
        hit("night_time", 0.5)

    c1h = float(row[IDX["card_cnt_1h"]])
    if _ok(c1h) and c1h >= 4:
        hit("card_velocity_1h", 2.0)
    c1m = float(row[IDX["card_cnt_1m"]])
    if _ok(c1m) and c1m >= 2:
        hit("card_velocity_1m", 2.0)
    ratio = float(row[IDX["amount_to_avg_24h"]])
    if _ok(ratio) and ratio > 5:
        hit("amount_spike_vs_avg", 1.5)
    dm = float(row[IDX["card_distinct_merch_1h"]])
    if _ok(dm) and dm >= 3:
        hit("many_merchants_1h", 1.0)
    mc = float(row[IDX["merch_cnt_1h"]])
    if _ok(mc) and mc >= 6:
        hit("merchant_burst_1h", 3.0)
    new_m = float(row[IDX["is_new_merchant"]])
    if _ok(new_m) and new_m == 1.0:
        if amount > 500:
            hit("new_merchant_large_amount", 1.0)
        if mcc in HIGH_RISK_MCC and _ok(ratio) and ratio > 3:
            hit("new_high_risk_merchant_spike", 1.5)

    # Logistic squash so 4 points is about 0.5.
    score = 1.0 / (1.0 + math.exp(-(pts - 4.0)))
    return score, hits


def rule_scores_batch(X: np.ndarray) -> np.ndarray:
    return np.array([rule_score(r)[0] for r in X], dtype=np.float64)
