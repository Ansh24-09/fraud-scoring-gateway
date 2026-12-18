"""Synthetic card-transaction generator in the spirit of PaySim.

Real labelled card data (PaySim, IEEE-CIS) lives on Kaggle behind a login, so
the repo ships a simulator that reproduces the fraud patterns the gateway is
meant to catch. ``train.py --data`` accepts a real CSV with the same columns.

Legitimate behaviour
    Each card has a home country, a typical ticket size, a daily rate, a set of
    regular merchants and an online share. Some cards travel, which produces
    legitimate foreign spend, so "foreign" alone is not a fraud signal.

Fraud scenarios
    card_testing      burst of tiny online charges at many merchants, then a cash-out
    account_takeover  several large charges at new, high-risk merchants, often abroad
    stealth           one moderately unusual charge; deliberately hard to catch
    merchant_breach   many different cards hit one compromised merchant in an hour
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np

START_TS = 1_767_225_600  # 2026-01-01T00:00:00Z
DAY = 86_400
COUNTRIES = ["IN", "US", "GB", "SG", "AE", "DE"]
HOME_P = [0.78, 0.08, 0.05, 0.04, 0.03, 0.02]
# Merchant category buckets 0-9; 7, 8, 9 are high risk (electronics, gift cards, travel).
MCC_P = [0.20, 0.16, 0.14, 0.12, 0.10, 0.08, 0.06, 0.06, 0.03, 0.05]
MCC_AMOUNT_MULT = [0.6, 0.8, 1.0, 1.0, 1.2, 1.4, 1.6, 2.5, 1.5, 3.0]
# Daytime-heavy hour profile (UTC used as local time for simplicity).
HOUR_W = np.array([1, 0.6, 0.4, 0.3, 0.3, 0.5, 1, 2, 3, 4, 4, 4.5, 5, 4.5, 4, 4, 4.5, 5, 5.5, 5.5, 5, 4, 3, 2])
HOUR_P = HOUR_W / HOUR_W.sum()

FIELDS = [
    "txn_id",
    "card_id",
    "merchant_id",
    "amount",
    "mcc",
    "country",
    "card_country",
    "channel",
    "ts",
    "is_fraud",
    "scenario",
]


def simulate(n_cards: int, n_merchants: int, days: int, seed: int) -> list[dict]:
    rng = np.random.default_rng(seed)

    m_mcc = rng.choice(10, size=n_merchants, p=MCC_P)
    m_country = rng.choice(COUNTRIES, size=n_merchants, p=[0.7, 0.1, 0.07, 0.05, 0.05, 0.03])
    m_online = rng.random(n_merchants) < np.where(np.isin(m_mcc, [7, 8, 9]), 0.75, 0.3)
    breached = rng.choice(n_merchants, size=max(3, n_merchants // 60), replace=False)
    high_risk = np.flatnonzero(np.isin(m_mcc, [7, 8, 9]))
    by_country = {c: np.flatnonzero(m_country == c) for c in COUNTRIES}

    c_home = rng.choice(COUNTRIES, size=n_cards, p=HOME_P)
    c_ticket = rng.lognormal(mean=3.6, sigma=0.7, size=n_cards)  # median ~ 37
    c_rate = rng.gamma(shape=2.0, scale=1.0, size=n_cards) + 0.2  # txns per day
    c_online = rng.beta(2, 4, size=n_cards)
    c_regulars = []
    for c in range(n_cards):
        home_pool = by_country[c_home[c]]
        pool = home_pool if len(home_pool) >= 30 else np.arange(n_merchants)
        c_regulars.append(rng.choice(pool, size=int(rng.integers(8, 30)), replace=False))

    rows: list[dict] = []
    end = START_TS + days * DAY

    def add(card, merch, amount, ts, fraud, scenario, channel=None):
        if channel is None:
            channel = "online" if m_online[merch] else "pos"
        rows.append(
            {
                "card_id": f"c{card:06d}",
                "merchant_id": f"m{merch:05d}",
                "amount": round(float(max(0.5, amount)), 2),
                "mcc": int(m_mcc[merch]),
                "country": str(m_country[merch]),
                "card_country": str(c_home[card]),
                "channel": channel,
                "ts": round(float(ts), 3),
                "is_fraud": int(fraud),
                "scenario": scenario,
            }
        )

    # Legitimate traffic, including travel episodes.
    for c in range(n_cards):
        trips = []
        if rng.random() < 0.15:
            t0 = START_TS + rng.uniform(0, max(1, days - 5) * DAY)
            dest = rng.choice([x for x in COUNTRIES if x != c_home[c]])
            trips.append((t0, t0 + rng.uniform(2, 7) * DAY, dest))
        n = rng.poisson(c_rate[c] * days)
        day_idx = rng.integers(0, days, size=n)
        hours = rng.choice(24, size=n, p=HOUR_P)
        secs = rng.uniform(0, 3600, size=n)
        for d, h, s_ in zip(day_idx, hours, secs, strict=False):
            ts = START_TS + d * DAY + h * 3600 + s_
            trip = next((t for t in trips if t[0] <= ts <= t[1]), None)
            if trip is not None:
                pool = by_country[trip[2]]
                merch = int(rng.choice(pool)) if len(pool) else int(rng.integers(n_merchants))
            elif rng.random() < 0.85:
                merch = int(rng.choice(c_regulars[c]))
            else:
                merch = int(rng.integers(n_merchants))
            amt = c_ticket[c] * MCC_AMOUNT_MULT[m_mcc[merch]] * rng.lognormal(0, 0.6)
            if rng.random() < 0.01:  # occasional legit big purchase
                amt *= rng.uniform(5, 20)
            channel = "online" if (m_online[merch] or rng.random() < c_online[c] * 0.3) else "pos"
            add(c, merch, amt, ts, 0, "legit", channel)

    n_legit = len(rows)
    target_fraud_txns = int(n_legit * 0.012)
    fraud_txns = 0
    while fraud_txns < target_fraud_txns:
        victim = int(rng.integers(n_cards))
        t = START_TS + rng.uniform(DAY, end - START_TS - DAY / 2)
        r = rng.random()
        if r < 0.30:  # card testing
            for _ in range(int(rng.integers(4, 12))):
                t += rng.uniform(5, 60)
                add(victim, int(rng.integers(n_merchants)), rng.uniform(0.5, 9.99), t, 1, "card_testing", "online")
                fraud_txns += 1
            for _ in range(int(rng.integers(1, 3))):
                t += rng.uniform(30, 600)
                add(victim, int(rng.choice(high_risk)), rng.uniform(300, 2500), t, 1, "card_testing", "online")
                fraud_txns += 1
        elif r < 0.60:  # account takeover
            abroad = rng.random() < 0.6
            pool = high_risk
            if abroad:
                foreign = np.flatnonzero((m_country != c_home[victim]) & np.isin(m_mcc, [7, 8, 9]))
                pool = foreign if len(foreign) else high_risk
            for _ in range(int(rng.integers(2, 6))):
                t += rng.uniform(120, 5400)
                amt = c_ticket[victim] * rng.uniform(3, 12)
                add(victim, int(rng.choice(pool)), amt, t, 1, "account_takeover", "online")
                fraud_txns += 1
        elif r < 0.82:  # stealth single charge
            if rng.random() < 0.4:
                t = START_TS + int((t - START_TS) // DAY) * DAY + rng.uniform(1, 5) * 3600
            merch = int(rng.integers(n_merchants))
            add(victim, merch, c_ticket[victim] * rng.uniform(1.5, 4), t, 1, "stealth", "online")
            fraud_txns += 1
        else:  # merchant breach: many cards, one merchant, one hour
            merch = int(rng.choice(breached))
            for _ in range(int(rng.integers(6, 20))):
                card = int(rng.integers(n_cards))
                add(card, merch, c_ticket[card] * rng.uniform(1, 3), t + rng.uniform(0, 3000), 1, "merchant_breach")
                fraud_txns += 1

    rows.sort(key=lambda x: x["ts"])
    for i, row in enumerate(rows):
        row["txn_id"] = f"t{i:08d}"
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cards", type=int, default=6000)
    ap.add_argument("--merchants", type=int, default=1500)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", type=Path, default=Path("data/transactions.csv"))
    a = ap.parse_args()
    rows = simulate(a.cards, a.merchants, a.days, a.seed)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with a.out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    n_fraud = sum(r["is_fraud"] for r in rows)
    print(f"wrote {len(rows):,} transactions ({n_fraud:,} fraud, {n_fraud / len(rows):.2%}) to {a.out}")


if __name__ == "__main__":
    main()
