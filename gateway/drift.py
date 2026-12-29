"""Compare recent traffic with what the model was trained on: ``python -m gateway.drift [--days 7]``.

The reference is ``<model>.reference.json`` next to the model: for each feature, and for the score, the
bin edges and how much of the training data fell into each bin. ``python -m training.reference`` makes it
from the training data and the finished model, without training anything.

The measure is the population stability index, PSI = sum((live - ref) * ln(live / ref)) over the bins.
By convention, below 0.1 is stable, 0.1 to 0.25 is a moderate shift and above 0.25 a major one. The outermost
bins hold values outside the range of the training data.

Drift says that traffic looks different, not that decisions are wrong; ``python -m gateway.evaluate`` tells
that. Values are binned in Postgres, so none of them leaves it.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

from .evaluate import DAY, positive
from .features import FEATURE_NAMES
from .offline import CommandError, require_ledger, run

MODERATE, MAJOR = 0.1, 0.25
MIN_ROWS = 1_000
FLOOR = 1e-4  # stands in for an empty bin, whose logarithm would be infinite
MAX_DISTINCT = 24  # up to this many distinct values, each gets its own bin
SCORE = "score"

# width_bucket(x, edges) is the number of edges <= x, like np.searchsorted(edges, x, side="right").
# A degraded decision has no velocity features, so it says nothing about them.
BINS = """
SELECT v.name, v.bin, count(*) AS n
FROM auth_ledger l CROSS JOIN LATERAL (VALUES {values}) v(name, bin)
WHERE l.event_ts >= $1 AND l.event_ts < $2 AND jsonb_typeof(l.features) = 'object' AND l.path <> 'degraded'
  AND v.bin IS NOT NULL
GROUP BY 1, 2
"""
SUMMARY = """
SELECT count(*) AS total,
       count(*) FILTER (WHERE path = 'degraded') AS degraded,
       count(*) FILTER (WHERE jsonb_typeof(features) = 'object' AND path <> 'degraded') AS used,
       count(*) FILTER (WHERE path = 'model' AND model_version = $3) AS scored,
       max(event_ts) - min(event_ts) AS span
FROM auth_ledger WHERE event_ts >= $1 AND event_ts < $2
"""


def reference_path(model_path: Path) -> Path:
    return model_path.with_suffix(".reference.json")


def make_edges(x: np.ndarray, bins: int = 10) -> list[float]:
    """Edges at the quantiles, or at each value if there are few, closed off at the smallest and largest value."""
    values = np.unique(x)
    if len(values) > MAX_DISTINCT:
        values = np.unique(np.quantile(x, np.arange(bins) / bins, method="inverted_cdf"))
    above = np.nextafter(x.max(), np.asarray(np.inf, dtype=x.dtype))
    return [float(v) for v in values] + [float(above)]


def count_bins(x: np.ndarray, edges: list[float]) -> list[int]:
    found = np.searchsorted(edges, x.astype(np.float64), side="right")
    return np.bincount(found, minlength=len(edges) + 1).tolist()


def psi(reference: list[int], live: list[int]) -> float:
    r, x = sum(reference), sum(live)
    total = 0.0
    for a, b in zip(reference, live, strict=True):
        p, q = max(a / r, FLOOR), max(b / x, FLOOR)
        total += (q - p) * math.log(q / p)
    return total


async def report(con, s, days: float) -> int:
    path = reference_path(s.model_path)
    if not path.exists():
        raise CommandError(f"{path} does not exist; make it with python -m training.reference")
    ref = json.loads(path.read_text())
    profile, version = ref["profile"], ref["model_version"]
    if set(profile) != {*FEATURE_NAMES, SCORE}:
        raise CommandError(f"{path} has other features than this version of the gateway; make it again")
    meta_path = s.model_path.with_suffix(".json")
    live_version = json.loads(meta_path.read_text()).get("version") if meta_path.exists() else None
    if live_version != version:
        raise CommandError(f"{path} belongs to model {version}, not {live_version}; make it again")
    await require_ledger(con)

    now = time.time()
    window = now - days * DAY, now + 3600
    summary = await con.fetchrow(SUMMARY, *window, version)
    print(f"Last {days:g} days: {summary['total']} decisions, {summary['used']} with all features")
    print(f"Reference: model {version}, {ref['rows']} rows of {ref['source']} data")
    if summary["degraded"]:
        print(f"Left out: {summary['degraded']} decided without velocity features")
    if not summary["used"]:
        print("Nothing to compare.")
        return 0

    names = [*FEATURE_NAMES, SCORE]
    values = [
        f"('{n}', width_bucket((l.features->>'{n}')::float8, ${i}::float8[]))" for i, n in enumerate(FEATURE_NAMES, 3)
    ]
    n = len(names) + 2
    values.append(
        f"('{SCORE}', CASE WHEN l.path = 'model' AND l.model_version = ${n + 1}"
        f" THEN width_bucket(l.score, ${n}::float8[]) END)"
    )
    edges = [profile[name]["edges"] for name in names]
    live = {name: [0] * len(profile[name]["counts"]) for name in names}
    for r in await con.fetch(BINS.format(values=", ".join(values)), *window, *edges, version):
        live[r["name"]][r["bin"]] = r["n"]

    results = [(psi(profile[k]["counts"], v), k, (v[0] + v[-1]) / sum(v)) for k, v in live.items() if sum(v)]
    print(f"\n{'':24}{'PSI':>7}  {'':10}outside the training range")
    for value, name, outside in sorted(results, reverse=True):
        level = "major" if value > MAJOR else "moderate" if value >= MODERATE else "stable"
        print(f"{name:24}{value:7.3f}  {level:10}{outside:.1%}")
    if not summary["scored"]:
        print("score: no decision by this model")

    print()
    if ref["source"] != "real":
        print(
            f"The model was trained on {ref['source']} data, so drift on real payments is expected. It is a reason not"
            " to trust the model's decisions yet, not a sign that something broke."
        )
    if min(summary["used"], summary["scored"] or summary["used"]) < MIN_ROWS:
        print(f"WARNING: fewer than {MIN_ROWS} decisions, so chance alone can look like drift")
    if summary["span"] < DAY:
        print("WARNING: less than a day of traffic, so hour_utc and the velocity features will differ")
    print("In the first 24 hours after the feature store starts empty, velocity features are too low.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gateway.drift", description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=positive, default=7, help="how far back to look, by event time (default 7)")
    a = ap.parse_args(argv)
    return run("drift", lambda con, s: report(con, s, a.days), read_only=True)


if __name__ == "__main__":
    sys.exit(main())
