"""Compare decisions with outcomes: ``python -m gateway.evaluate [--days 90]``.

Reports precision, recall and false-positive rate with 95% confidence intervals, for each mode on its
own, because in enforce mode a declined payment never happens and so rarely gets an outcome. It covers:

* the gateway: the decisions in the ledger, on every path, at whatever thresholds applied then
* the live model: its recorded scores, at the thresholds in use now
* each challenger model, next to the live one on the same transactions

One transaction counts once. If it was decided more than once, the first decision counts (by event time,
then by order in the ledger): that is the one a caller normally acted on. Outcomes name the transaction only,
so a txn_id that was used again for another payment can't be told apart; the report counts such cases.

Everything is counted in Postgres, so no transaction, card or merchant reaches the output.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from .offline import require_ledger, run, table_exists, wilson
from .outcomes import CURRENT
from .schemas import Mode
from .scorer import live_thresholds

DAY = 86_400
LATE_DAYS = 60  # fraud is usually reported within this time, by a chargeback at the latest
SMALL = 100

# $1 and $2 bound the event time.
FIRST = """
SELECT DISTINCT ON (caller, txn_id) *, count(*) OVER (PARTITION BY caller, txn_id) AS n_decisions
FROM auth_ledger WHERE event_ts >= $1 AND event_ts < $2
ORDER BY caller, txn_id, event_ts, id
"""
COUNTS = """
WITH d AS ({first}), o AS ({outcomes})
SELECT d.mode, d.decision, o.outcome,
       d.path = 'model' AND d.model_version IS NOT DISTINCT FROM $3 AS live,
       CASE WHEN d.score >= $5 THEN 'DECLINE' WHEN d.score >= $4 THEN 'REVIEW' ELSE 'APPROVE' END AS at_live,
       d.event_ts > $6 AS recent, d.n_decisions > 1 AS repeated, count(*) AS n
FROM d LEFT JOIN o USING (caller, txn_id)
GROUP BY 1, 2, 3, 4, 5, 6, 7
"""
DELAYS = """
WITH d AS ({first}), o AS ({outcomes})
SELECT percentile_cont(ARRAY[0.5, 0.9]) WITHIN GROUP (ORDER BY extract(epoch FROM o.confirmed_at) - d.event_ts)
FROM d JOIN o USING (caller, txn_id) WHERE o.outcome <> 'legitimate'
"""
CHALLENGERS = """
WITH d AS ({first}), o AS ({outcomes})
SELECT d.mode, c.model_version, d.model_version AS live_version, d.decision AS live, c.decision AS challenger,
       o.outcome, count(*) AS n
FROM d JOIN challenger_scores c USING (decision_id) LEFT JOIN o USING (caller, txn_id)
WHERE d.path = 'model'
GROUP BY 1, 2, 3, 4, 5, 6
"""
NO_OUTCOMES = "SELECT NULL::text AS caller, NULL::text AS txn_id, NULL::text AS outcome, now() AS confirmed_at LIMIT 0"

FLAGGED = {"REVIEW or DECLINE": ("REVIEW", "DECLINE"), "DECLINE only": ("DECLINE",)}


def share(hits: int, n: int) -> str:
    if n == 0:
        return "no data"
    low, high = wilson(hits, n)
    return f"{hits / n:.1%} (95% CI {low:.1%} to {high:.1%}; {hits}/{n})"


def scores(cells: Counter, is_fraud: Callable[[str], bool | None]) -> list[str]:
    """``cells`` counts (decision, outcome). Transactions without a usable outcome are left out."""
    out = []
    for name, flagged in FLAGGED.items():
        c: Counter = Counter()
        for (decision, outcome), n in cells.items():
            if (bad := is_fraud(outcome)) is not None:
                c[decision in flagged, bad] += n
        tp, fp, fn, tn = c[True, True], c[True, False], c[False, True], c[False, False]
        out += [
            f"    {name}",
            f"      precision            {share(tp, tp + fp)}",
            f"      recall               {share(tp, tp + fn)}",
            f"      false-positive rate  {share(fp, fp + tn)}",
        ]
    return out


def tally(rows, key: Callable) -> Counter:
    c: Counter = Counter()
    for r in rows:
        c[key(r)] += r["n"]
    return c


def warnings(mode: str, rows: list, is_fraud: Callable[[str], bool | None]) -> list[str]:
    out = []
    total = sum(r["n"] for r in rows)
    truth = tally(rows, lambda r: is_fraud(r["outcome"]))
    for kind, n in (("fraud", truth[True]), ("legitimate", truth[False])):
        if n < SMALL:
            out.append(f"only {n} transactions with the outcome {kind}: the numbers can be far off")
    if truth[True] and not truth[False]:
        out.append("without legitimate outcomes, precision and the false-positive rate mean nothing")
    if recent := sum(r["n"] for r in rows if r["recent"]):
        out.append(
            f"{recent} of {total} transactions are less than {LATE_DAYS} days old. Fraud is often reported weeks later,"
            " so some fraud among them is not known yet and recall may look too high"
        )
    known = tally(rows, lambda r: (r["decision"] != "APPROVE", r["outcome"] is not None))
    flagged, passed = known[True, True] + known[True, False], known[False, True] + known[False, False]
    if flagged and passed:
        a, b = known[True, True] / flagged, known[False, True] / passed
        if max(a, b) > 1.5 * min(a, b):
            out.append(
                f"{a:.0%} of the flagged transactions have an outcome, but {b:.0%} of the approved ones:"
                " the numbers favour whichever group was checked more"
            )
    if mode == Mode.enforce:
        out.append(
            "declined payments were stopped, so most of them never get an outcome. Only watch mode shows them all"
        )
    return out


async def report(con, s, since: float, until: float, chargebacks: str) -> int:
    await require_ledger(con)

    def is_fraud(outcome: str | None) -> bool | None:
        if outcome == "chargeback":
            return True if chargebacks == "fraud" else None
        return None if outcome is None else outcome == "fraud"

    meta_path = s.model_path.with_suffix(".json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    review, decline = live_thresholds(meta, s.review_threshold, s.decline_threshold)
    version = meta.get("version", s.model_path.stem)
    has_outcomes = await table_exists(con, "txn_outcomes")
    parts = {"first": FIRST, "outcomes": CURRENT if has_outcomes else NO_OUTCOMES}

    rows = await con.fetch(
        COUNTS.format(**parts), since, until, version, review, decline, time.time() - LATE_DAYS * DAY
    )
    days = " to ".join(datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M") for t in (since, until))
    print(f"Transactions from {days} UTC (event time)")
    if not rows:
        print("There are none.")
        return 0
    if not has_outcomes:
        print("No outcomes have been loaded yet, see python -m gateway.outcomes")
    challengers = []
    if await table_exists(con, "challenger_scores"):
        challengers = await con.fetch(CHALLENGERS.format(**parts), since, until)

    for mode in sorted({r["mode"] for r in rows}):
        mine = [r for r in rows if r["mode"] == mode]
        n, by = sum(r["n"] for r in mine), tally(mine, lambda r: r["outcome"])
        effect = "recorded only, every caller got APPROVE" if mode == Mode.watch else "applied"
        print(f"\n{mode} mode (decisions {effect}): {n} transactions")
        print(
            f"  with an outcome  {n - by[None]}: "
            + ", ".join(f"{by[o]} {o}" for o in ("fraud", "chargeback", "legitimate"))
        )
        print(f"  no outcome yet   {by[None]} ({by[None] / n:.1%})")
        if repeated := sum(r["n"] for r in mine if r["repeated"]):
            print(f"  decided more than once  {repeated}; the first decision counts")
        if chargebacks == "exclude":
            print("  chargebacks are left out")
        print("\n  Gateway, all paths, decisions as recorded")
        print(*scores(tally(mine, lambda r: (r["decision"], r["outcome"])), is_fraud), sep="\n")
        live = [r for r in mine if r["live"]]
        print(f"\n  Model {version} at the live thresholds (review {review:.4g}, decline {decline:.4g})")
        print(*scores(tally(live, lambda r: (r["at_live"], r["outcome"])), is_fraud), sep="\n")
        pairs = [r for r in challengers if r["mode"] == mode]
        for new, old in sorted({(r["model_version"], r["live_version"]) for r in pairs}):
            both = [r for r in pairs if (r["model_version"], r["live_version"]) == (new, old)]
            total, differ = sum(r["n"] for r in both), sum(r["n"] for r in both if r["live"] != r["challenger"])
            print(
                f"\n  Challenger {new} against {old}: {total} transactions scored by both, {differ} decided differently"
            )
            for who, column in ((f"live {old}", "live"), (f"challenger {new}", "challenger")):
                print(f"   {who}")
                print(*scores(tally(both, lambda r, c=column: (r[c], r["outcome"])), is_fraud), sep="\n")
        for w in warnings(mode, mine, is_fraud):
            print(f"  WARNING: {w}")

    delays = await con.fetchval(DELAYS.format(**parts), since, until)
    if delays:
        print(
            f"\nFraud and chargebacks were confirmed after {delays[0] / DAY:.0f} days (median),"
            f" 90% within {delays[1] / DAY:.0f}."
        )
    return 0


def positive(raw: str) -> float:
    if not 0 < (x := float(raw)) <= 36_500:
        raise ValueError
    return x


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gateway.evaluate", description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=positive, default=90, help="how far back to look, by event time (default 90)")
    ap.add_argument("--skip-days", type=float, default=0, help="leave out the latest days, whose fraud isn't known yet")
    ap.add_argument(
        "--chargebacks",
        choices=("fraud", "exclude"),
        default="fraud",
        help="count chargebacks as fraud (default), or leave them out: some are disputes about the goods",
    )
    a = ap.parse_args(argv)
    now = time.time()
    # Without --skip-days, include events slightly ahead of this clock.
    until = now - a.skip_days * DAY if a.skip_days else now + 3600
    return run("evaluate", lambda con, s: report(con, s, now - a.days * DAY, until, a.chargebacks), read_only=True)


if __name__ == "__main__":
    sys.exit(main())
