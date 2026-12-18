"""Train LightGBM, compare it with the rules baseline, export to ONNX.

Features are built by replaying the transactions in time order through
``gateway.features.ReferenceFeatureState``, the same definitions the online
Redis script implements, so offline and online features match.

The split is by time (train on the past, test on the future), never random,
because a random split leaks a card's future velocity into training.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import lightgbm as lgb
import numpy as np
import onnxruntime as ort
import pandas as pd
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score

from gateway.features import FEATURE_NAMES, Event, ReferenceFeatureState
from gateway.pipeline import RULE_DECLINE, RULE_REVIEW
from gateway.rules import rule_scores_batch

DAY = 86_400


def build_features(df: pd.DataFrame) -> np.ndarray:
    state = ReferenceFeatureState()
    X = np.empty((len(df), len(FEATURE_NAMES)), dtype=np.float32)
    cols = ["txn_id", "card_id", "merchant_id", "amount", "mcc", "country", "card_country", "channel", "ts"]
    for i, r in enumerate(df[cols].itertuples(index=False, name=None)):
        X[i] = state.row(Event(*r))
    return X


def threshold_at_fpr(y: np.ndarray, s: np.ndarray, fpr: float) -> float:
    neg = np.sort(s[y == 0])
    k = int(np.ceil((1 - fpr) * len(neg))) - 1
    return float(neg[min(max(k, 0), len(neg) - 1)]) + 1e-9


def at_threshold(y: np.ndarray, s: np.ndarray, t: float) -> dict:
    pred = s >= t
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    return {
        "threshold": round(float(t), 6),
        "recall": tp / max(1, int((y == 1).sum())),
        "precision": tp / max(1, tp + fp),
        "fpr": fp / max(1, int((y == 0).sum())),
        "flagged": int(pred.sum()),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path("data/transactions.csv"))
    ap.add_argument("--out", type=Path, default=Path("models/fraud_lgbm.onnx"))
    ap.add_argument("--report", type=Path, default=Path("reports"))
    ap.add_argument("--test-days", type=int, default=8)
    ap.add_argument("--val-days", type=int, default=3)
    a = ap.parse_args()

    df = pd.read_csv(a.data, dtype={"card_id": str, "merchant_id": str, "txn_id": str})
    df = df.sort_values("ts", kind="stable").reset_index(drop=True)
    t = time.perf_counter()
    X = build_features(df)
    print(f"built {X.shape} features in {time.perf_counter() - t:.1f}s")
    y = df["is_fraud"].to_numpy()

    t_end = df["ts"].max()
    test_mask = df["ts"].to_numpy() > t_end - a.test_days * DAY
    val_mask = (~test_mask) & (df["ts"].to_numpy() > t_end - (a.test_days + a.val_days) * DAY)
    # The first day has no velocity history; drop it from training.
    warm = df["ts"].to_numpy() > df["ts"].min() + DAY
    train_mask = (~test_mask) & (~val_mask) & warm

    params = dict(
        objective="binary",
        learning_rate=0.05,
        num_leaves=31,
        min_child_samples=50,
        feature_fraction=0.9,
        bagging_fraction=0.8,
        bagging_freq=1,
        lambda_l2=1.0,
        metric="average_precision",
        verbose=-1,
        seed=7,
        num_threads=4,
    )
    dtrain = lgb.Dataset(X[train_mask], y[train_mask], feature_name=FEATURE_NAMES)
    dval = lgb.Dataset(X[val_mask], y[val_mask], reference=dtrain)
    booster = lgb.train(
        params,
        dtrain,
        num_boost_round=2000,
        valid_sets=[dval],
        callbacks=[lgb.early_stopping(100, verbose=False), lgb.log_evaluation(0)],
    )
    print(f"best iteration {booster.best_iteration}")

    # Pick operating thresholds on validation, report on test.
    p_val = booster.predict(X[val_mask], num_iteration=booster.best_iteration)
    review_t = threshold_at_fpr(y[val_mask], p_val, 0.01)  # step-up for ~1% of good customers
    decline_t = threshold_at_fpr(y[val_mask], p_val, 0.001)  # hard decline ~0.1% of good customers

    Xte, yte = X[test_mask], y[test_mask]
    p_te = booster.predict(Xte, num_iteration=booster.best_iteration)
    r_te = rule_scores_batch(Xte)

    rules_review = at_threshold(yte, r_te, RULE_REVIEW)
    model_at_rules_fpr = at_threshold(yte, p_te, threshold_at_fpr(yte, p_te, rules_review["fpr"]))
    report = {
        "rows": {"train": int(train_mask.sum()), "val": int(val_mask.sum()), "test": int(test_mask.sum())},
        "fraud_rate_test": float(yte.mean()),
        "pr_auc": {
            "model": float(average_precision_score(yte, p_te)),
            "rules": float(average_precision_score(yte, r_te)),
        },
        "roc_auc": {"model": float(roc_auc_score(yte, p_te)), "rules": float(roc_auc_score(yte, r_te))},
        "rules_operating_point": rules_review,
        "model_at_same_fpr_as_rules": model_at_rules_fpr,
        "rules_decline_point": at_threshold(yte, r_te, RULE_DECLINE),
        "model_review_point": at_threshold(yte, p_te, review_t),
        "model_decline_point": at_threshold(yte, p_te, decline_t),
        "recall_by_scenario_at_review": {},
    }
    scen = df.loc[test_mask, "scenario"].to_numpy()
    for name in sorted(set(scen) - {"legit"}):
        m = scen == name
        report["recall_by_scenario_at_review"][name] = {
            "model": float((p_te[m] >= review_t).mean()),
            "rules": float((r_te[m] >= RULE_REVIEW).mean()),
            "n": int(m.sum()),
        }

    # ONNX export and parity check against LightGBM itself.
    from onnxmltools import convert_lightgbm
    from onnxmltools.convert.common.data_types import FloatTensorType

    booster_best = lgb.Booster(model_str=booster.model_to_string(num_iteration=booster.best_iteration))
    onx = convert_lightgbm(
        booster_best,
        initial_types=[("features", FloatTensorType([None, len(FEATURE_NAMES)]))],
        zipmap=False,
        target_opset=15,
    )
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_bytes(onx.SerializeToString())
    sess = ort.InferenceSession(str(a.out), providers=["CPUExecutionProvider"])
    onnx_p = sess.run([sess.get_outputs()[-1].name], {"features": Xte[:20000]})[0][:, 1]
    max_diff = float(np.abs(onnx_p - p_te[:20000]).max())
    report["onnx_max_abs_diff_vs_lightgbm"] = max_diff
    assert max_diff < 1e-4, f"ONNX output drifted from LightGBM: {max_diff}"

    # Single-row inference latency, the shape the gateway uses.
    one = Xte[:1]
    for _ in range(500):
        sess.run(None, {"features": one})
    lat = []
    for i in range(5000):
        r = Xte[i : i + 1]
        t0 = time.perf_counter_ns()
        sess.run(None, {"features": r})
        lat.append((time.perf_counter_ns() - t0) / 1000)
    report["onnx_single_row_us"] = {"p50": float(np.percentile(lat, 50)), "p99": float(np.percentile(lat, 99))}

    imp = booster.feature_importance("gain")
    report["feature_importance_gain"] = dict(
        sorted(((n, float(v)) for n, v in zip(FEATURE_NAMES, imp, strict=False)), key=lambda kv: -kv[1])
    )

    version = "lgbm-" + datetime.now(UTC).strftime("%Y%m%d%H%M")
    meta = {
        "version": version,
        "features": FEATURE_NAMES,
        "best_iteration": booster.best_iteration,
        "thresholds": {"review": review_t, "decline": decline_t},
        "test_metrics": report,
    }
    a.out.with_suffix(".json").write_text(json.dumps(meta, indent=2))

    a.report.mkdir(parents=True, exist_ok=True)
    (a.report / "training_metrics.json").write_text(json.dumps(report, indent=2))
    _plot(yte, p_te, r_te, rules_review, model_at_rules_fpr, a.report / "pr_curve.png")
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "pr_auc",
                    "rules_operating_point",
                    "model_at_same_fpr_as_rules",
                    "model_review_point",
                    "model_decline_point",
                    "recall_by_scenario_at_review",
                    "onnx_single_row_us",
                )
            },
            indent=2,
        )
    )


def _plot(y, p_model, p_rules, rules_pt, model_pt, path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(6.4, 4.6), dpi=140)
    for s, label, color in ((p_model, "LightGBM (ONNX)", "#2a6fdb"), (p_rules, "Rules baseline", "#e07b39")):
        prec, rec, _ = precision_recall_curve(y, s)
        ax.plot(rec, prec, label=f"{label}  PR-AUC {average_precision_score(y, s):.3f}", color=color, lw=2)
    ax.scatter([rules_pt["recall"]], [rules_pt["precision"]], color="#e07b39", zorder=5)
    ax.scatter([model_pt["recall"]], [model_pt["precision"]], color="#2a6fdb", zorder=5)
    ax.annotate(
        f"same FPR {rules_pt['fpr']:.2%}",
        (model_pt["recall"], model_pt["precision"]),
        textcoords="offset points",
        xytext=(-90, -18),
        fontsize=8,
    )
    ax.set_xlabel("Recall (share of fraud caught)")
    ax.set_ylabel("Precision")
    ax.set_title("Held-out last 8 days: model vs rules")
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1.02)
    ax.grid(alpha=0.3)
    ax.legend(loc="lower left", frameon=False)
    fig.tight_layout()
    fig.savefig(path)


if __name__ == "__main__":
    main()
