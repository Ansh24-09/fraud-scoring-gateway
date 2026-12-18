"""Turn reports/bench/*.json into reports/latency.png and a markdown table."""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

ORDER = ["baseline_1500tps", "chaos_thread_3pct_spikes", "chaos_model_always_slow", "baseline_2500tps"]
NAMES = {
    "baseline_1500tps": "1,500 TPS\nhealthy",
    "chaos_thread_3pct_spikes": "1,000 TPS\n3% model spikes\n(thread mode)",
    "chaos_model_always_slow": "1,000 TPS\nmodel always slow\n(inline mode)",
    "baseline_2500tps": "2,500 TPS\noverload",
}


def main() -> None:
    runs = {p.stem: json.loads(p.read_text()) for p in Path("reports/bench").glob("*.json")}
    labels = [k for k in ORDER if k in runs]
    qs = [("p50", "#9ec5f8"), ("p99", "#2a6fdb"), ("p999", "#0b3c8c")]
    x = np.arange(len(labels))
    fig, ax = plt.subplots(figsize=(8, 4.4), dpi=140)
    for i, (q, color) in enumerate(qs):
        vals = [runs[k]["client_ms"][q] for k in labels]
        bars = ax.bar(x + (i - 1) * 0.26, vals, 0.26, label=q.replace("p999", "p99.9"), color=color)
        ax.bar_label(bars, fmt="%.1f", fontsize=7, padding=1)
    ax.set_yscale("log")
    ax.set_ylabel("End-to-end latency, ms (log)")
    ax.set_xticks(x, [NAMES[k] for k in labels], fontsize=8)
    ax.axhline(10, color="#c0392b", lw=1, ls="--")
    ax.text(-0.45, 11, "10 ms budget", color="#c0392b", fontsize=8, ha="left")
    ax.legend(frameon=False, fontsize=8, loc="upper left")
    ax.set_title("Client-observed latency (open-loop load, 4 vCPU shared with load generator)", fontsize=9)
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig("reports/latency.png")

    print("| Scenario | Requests | Errors | p50 | p99 | p99.9 | In-service p99 | Fallback rate |")
    print("|---|---|---|---|---|---|---|---|")
    for k in labels:
        r = runs[k]
        c, s = r["client_ms"], r["server_ms"]
        print(
            f"| {NAMES[k].replace(chr(10), ' ')} | {r['requests']:,} | {r['errors']} | {c['p50']:.1f} ms "
            f"| {c['p99']:.1f} ms | {c['p999']:.1f} ms | {s['p99']:.1f} ms | {r['fallback_rate']:.2%} |"
        )


if __name__ == "__main__":
    main()
