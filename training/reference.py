"""Make the reference profile for ``python -m gateway.drift``: ``python -m training.reference``.

Run it after every training. It trains nothing and changes nothing in the model: it replays the training
data through the same feature code and writes ``<model>.reference.json`` next to the model, which holds only
bin edges and counts. It belongs there because the profile is valid for that model only, and because the
Docker image ships ``models/`` but not ``training/`` or the data.

Features come from the rows the model was trained on. Scores come from the held-out test days, because a model
is surer of rows it has seen, which would look like drift later.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from gateway.drift import SCORE, count_bins, make_edges, reference_path
from gateway.features import FEATURE_NAMES
from gateway.scorer import OnnxScorer

from .train import DAY, build_features


def split(ts: np.ndarray, test_days: int, val_days: int) -> tuple[np.ndarray, np.ndarray]:
    """The (training, test) rows, as training.train chooses them."""
    end = ts.max()
    return (ts > ts.min() + DAY) & (ts <= end - (test_days + val_days) * DAY), ts > end - test_days * DAY


def build_profile(X: np.ndarray, scores: np.ndarray) -> dict:
    columns = {name: X[:, i] for i, name in enumerate(FEATURE_NAMES)}
    columns[SCORE] = np.round(scores.astype(np.float64), 6)  # as in the ledger
    profile = {}
    for name, x in columns.items():
        edges = make_edges(x)
        profile[name] = {"edges": edges, "counts": count_bins(x, edges)}
    return profile


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path("data/transactions.csv"))
    ap.add_argument("--model", type=Path, default=Path("models/fraud_lgbm.onnx"))
    ap.add_argument("--out", type=Path, help="default: next to the model")
    ap.add_argument("--source", choices=("simulated", "public", "real"), default="simulated", help="what the data is")
    ap.add_argument("--test-days", type=int, default=8)
    ap.add_argument("--val-days", type=int, default=3)
    a = ap.parse_args(argv)

    df = pd.read_csv(a.data, dtype={"card_id": str, "merchant_id": str, "txn_id": str})
    df = df.sort_values("ts", kind="stable").reset_index(drop=True)
    train, test = split(df["ts"].to_numpy(), a.test_days, a.val_days)
    model = OnnxScorer(a.model)
    X = build_features(df)
    scores = model.score_batch(X[test])

    # The model's own report says what it was trained on, so other data is noticed.
    trained = model.meta["test_metrics"]
    flagged = int((scores >= model.meta["thresholds"]["review"]).sum())
    here = (int(train.sum()), int(test.sum()))
    there = (trained["rows"]["train"], trained["rows"]["test"])
    if here != there or abs(flagged - trained["model_review_point"]["flagged"]) > 2:
        raise SystemExit(f"{a.data} is not the data that {model.version} was trained on")

    out = a.out or reference_path(a.model)
    profile = build_profile(X[train], scores)
    result = {"model_version": model.version, "source": a.source, "rows": here[0], "profile": profile}
    out.write_text(json.dumps(result, indent=1) + "\n")
    print(f"wrote {out}: {here[0]} training rows, {here[1]} scores from held-out days")


if __name__ == "__main__":
    main()
