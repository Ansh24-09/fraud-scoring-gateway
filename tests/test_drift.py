"""Drift against the reference profile."""

import json
import time

import numpy as np
import pytest

from gateway import drift
from gateway.config import ROOT
from gateway.features import FEATURE_NAMES
from tests.test_outcomes import DSN, VERSION, db, decision, record  # noqa: F401  (db is a fixture)

REFERENCE = json.loads((ROOT / "models/fraud_lgbm.reference.json").read_text())
needs_postgres = pytest.mark.skipif(not DSN, reason="TEST_POSTGRES_DSN not set")


def test_the_reference_belongs_to_the_committed_model():
    assert REFERENCE["model_version"] == VERSION and REFERENCE["source"] == "simulated"
    assert set(REFERENCE["profile"]) == {*FEATURE_NAMES, "score"}
    for p in REFERENCE["profile"].values():
        assert p["edges"] == sorted(p["edges"]) and len(p["counts"]) == len(p["edges"]) + 1
        assert p["counts"][0] == p["counts"][-1] == 0  # nothing in the training data is outside its own range


def test_psi():
    assert drift.psi([10, 20, 70], [100, 200, 700]) == pytest.approx(0)
    assert drift.psi([50, 50], [90, 10]) == pytest.approx(0.4 * np.log(1.8) - 0.4 * np.log(0.2))
    assert 0 < drift.psi([100, 0], [0, 100]) < 20  # empty bins don't make it infinite


@pytest.mark.parametrize("x", [np.arange(1000), np.zeros(50), np.array([0, 1] * 20), np.r_[np.zeros(900), 1:101]])
def test_bins(x):
    x = x.astype(np.float32)
    edges = drift.make_edges(x)
    counts = drift.count_bins(x, edges)
    assert sum(counts) == len(x) and counts[0] == counts[-1] == 0
    assert drift.count_bins(np.array([x.min() - 1, x.max() + 1]), edges) == [1, *[0] * (len(edges) - 1), 1]


def sample(name, n, rng):
    """Values that fall into the reference's bins in the reference's proportions."""
    p = REFERENCE["profile"][name]
    share = np.array(p["counts"][1:-1]) / sum(p["counts"])
    return np.array(p["edges"][:-1])[rng.choice(len(share), n, p=share)]


def traffic(n, seed=1, **override):
    rng = np.random.default_rng(seed)
    columns = {name: sample(name, n, rng) for name in REFERENCE["profile"]} | override
    now = time.time()
    return [
        decision(
            f"t{i}",
            ts=now - 6 * 86_400 * i / n,
            features={f: float(columns[f][i]) for f in FEATURE_NAMES},
            score=float(columns["score"][i]),
        )
        for i in range(n)
    ]


def table(out):
    return {
        p[0]: (float(p[1]), p[2], p[3]) for p in map(str.split, out.splitlines()) if p and p[0] in REFERENCE["profile"]
    }


@needs_postgres
def test_same_distribution_is_stable_and_a_shift_is_found(db, capsys):  # noqa: F811
    n = 3000
    record(
        *traffic(n, amount=np.full(n, 1e6), mcc=np.full(n, 3.0)),
        decision("degraded", age_days=1, path="degraded", features={f: None for f in FEATURE_NAMES}),
        decision("hard", "DECLINE", age_days=1, path="hard_rule", score=None),
        decision("older-model", "DECLINE", age_days=1, model_version="older"),
    )
    assert drift.main([]) == 0
    out = capsys.readouterr().out
    rows = table(out)
    assert set(rows) == set(REFERENCE["profile"])
    assert rows["amount"][1:] == ("major", "100.0%") and rows["mcc"][1:] == ("major", "0.0%")
    assert {k for k, v in rows.items() if v[1] != "stable"} == {"amount", "mcc"}, rows
    assert "3003 decisions, 3000 with all features" in out and "1 decided without velocity features" in out
    assert "drift on real payments is expected" in out and "WARNING" not in out


@needs_postgres
def test_little_or_no_traffic(db, capsys):  # noqa: F811
    record()
    assert drift.main([]) == 0 and "Nothing to compare" in capsys.readouterr().out
    record(*[{**e, "ts": time.time()} for e in traffic(5)])
    assert drift.main([]) == 0
    out = capsys.readouterr().out
    assert "fewer than 1000 decisions" in out and "less than a day of traffic" in out


@needs_postgres
def test_a_reference_for_another_model_is_refused(db, capsys, tmp_path, monkeypatch):  # noqa: F811
    record()
    monkeypatch.setenv("MODEL_PATH", str(tmp_path / "m.onnx"))
    assert drift.main([]) == 1 and "training.reference" in capsys.readouterr().err
    (tmp_path / "m.reference.json").write_text(json.dumps(REFERENCE))
    (tmp_path / "m.json").write_text(json.dumps({"version": "newer"}))
    assert drift.main([]) == 1 and "not newer" in capsys.readouterr().err
