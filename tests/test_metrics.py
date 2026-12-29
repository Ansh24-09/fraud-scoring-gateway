"""The dashboard and the metrics behind it."""

import json
import re
import subprocess
import sys

from prometheus_client import REGISTRY

from gateway import app  # noqa: F401  (registers every metric)
from gateway.config import ROOT
from gateway.schemas import Decision, DecisionPath

DASHBOARD = json.loads((ROOT / "deploy/grafana/dashboards/fraud-gateway.json").read_text())


def test_dashboard_only_uses_metrics_that_exist():
    known = {n for names in REGISTRY._collector_to_names.values() for n in names}
    exprs = [t["expr"] for p in DASHBOARD["panels"] for t in p["targets"]]
    used = {n for e in exprs for n in re.findall(r"\bfraud_\w+", e)}
    assert used and used <= known


def test_dashboard_panels_do_not_overlap():
    cells = set()
    for p in DASHBOARD["panels"]:
        g = p["gridPos"]
        mine = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not mine & cells and g["x"] + g["w"] <= 24, p["title"]
        cells |= mine
    assert len({p["id"] for p in DASHBOARD["panels"]}) == len(DASHBOARD["panels"])


def test_counters_start_at_zero():
    """rate() can't see the first event of a series that appears together with it, so rare failures would be hidden."""
    code = "import gateway.metrics; from prometheus_client import generate_latest; print(generate_latest().decode())"
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    source = "\n".join(p.read_text() for p in (ROOT / "gateway").glob("*.py") if p.name != "metrics.py")
    for counter, name in (("FALLBACKS", "fraud_fallbacks"), ("IDEMPOTENCY_SKIPPED", "fraud_idempotency_skipped")):
        calls = re.findall(rf"{counter}\.labels\((.*)", source)
        reasons = {r for c in calls for r in re.findall(r'"(\w+)"', c)}
        assert len(reasons) >= 4
        for reason in reasons:
            assert f'{name}_total{{reason="{reason}"}} 0.0' in out
    for d in Decision:
        for p in DecisionPath:
            assert f'fraud_decisions_total{{decision="{d.value}",path="{p.value}"}} 0.0' in out
