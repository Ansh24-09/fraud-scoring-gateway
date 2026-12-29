"""Open-loop load generator.

Sends transactions from the dataset at a fixed rate, in event-time order, so
velocity windows fill the way they would in production. Latency is measured
from each request's *scheduled* send time, not from when it was actually sent,
which avoids coordinated omission: if the server stalls, the queueing delay
shows up in the percentiles instead of being hidden.

    python -m bench.loadtest --rps 1500 --seconds 60 --procs 2

If the gateway needs an API key, put it in the API_KEY environment variable.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import multiprocessing as mp
import os
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

import aiohttp
import numpy as np


class Refused(Exception):
    """The gateway refuses the whole run (key or timestamps), so its numbers would mean nothing."""


async def check_refused(resp: aiohttp.ClientResponse) -> None:
    if resp.status == 401:
        problem = "the API_KEY sent is wrong or no longer listed" if _api_key() else "API_KEY is not set"
        raise Refused(
            f"the gateway answered 401 ({problem}). Set API_KEY to a key whose entry is in the gateway's API_KEYS."
        )
    if resp.status == 422 and "too old" in (await resp.text()).lower():
        raise Refused(
            "the gateway refuses the dataset's old timestamps. Restart it with MAX_EVENT_AGE_S=off "
            "(bench/serve.sh does this by default)."
        )


def _api_key() -> str:
    # From the environment, not a flag: command lines are visible in the process list.
    return os.getenv("API_KEY", "").strip()


def load_rows(path: Path, n: int, offset: int) -> list[dict]:
    rows = []
    with path.open() as f:
        for i, r in enumerate(csv.DictReader(f)):
            if i < offset:
                continue
            if len(rows) >= n:
                break
            rows.append(r)
    return rows


async def _run(url: str, rows: list[dict], rps: float, start_at: float, run_id: str) -> dict:
    lat_ms: list[float] = []
    server_ms: list[float] = []
    paths: Counter = Counter()
    decisions: Counter = Counter()
    errors = 0
    shed_ms: list[float] = []
    key = _api_key()
    headers = {"X-API-Key": key} if key else None
    conn = aiohttp.TCPConnector(limit=512)
    async with aiohttp.ClientSession(connector=conn, json_serialize=json.dumps, headers=headers) as sess:

        async def one(i: int, r: dict) -> None:
            nonlocal errors
            scheduled = start_at + i / rps
            delay = scheduled - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            body = {
                "txn_id": f"{run_id}-{r['txn_id']}",
                "card_id": r["card_id"],
                "merchant_id": r["merchant_id"],
                "amount": float(r["amount"]),
                "mcc": int(r["mcc"]),
                "country": r["country"],
                "card_country": r["card_country"],
                "channel": r["channel"],
                "ts": float(r["ts"]),
            }
            try:
                async with sess.post(url, json=body) as resp:
                    if resp.status == 503:  # overload protection: refused on purpose, so not an error
                        await resp.read()  # or aiohttp would close the connection
                        shed_ms.append((time.perf_counter() - scheduled) * 1000)
                        return
                    if resp.status != 200:
                        await check_refused(resp)
                    data = await resp.json()
                    if resp.status != 200:
                        errors += 1
                        return
            except Refused:
                raise
            except Exception:
                errors += 1
                return
            lat_ms.append((time.perf_counter() - scheduled) * 1000)
            server_ms.append(data["latency_ms"])
            paths[data["path"]] += 1
            decisions[data["decision"]] += 1

        await asyncio.gather(*(one(i, r) for i, r in enumerate(rows)))
    return {
        "lat": lat_ms,
        "server": server_ms,
        "paths": dict(paths),
        "decisions": dict(decisions),
        "errors": errors,
        "shed_ms": shed_ms,
    }


def _worker(args) -> dict:
    url, rows, rps, start_wall, run_id = args
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    # Convert the shared wall-clock start into this process's perf_counter timeline.
    start_at = time.perf_counter() + (start_wall - time.time())
    try:
        return asyncio.run(_run(url, rows, rps, start_at, run_id))
    except Refused as e:
        return {"refused": str(e)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000/v1/authorize")
    ap.add_argument("--data", type=Path, default=Path("data/transactions.csv"))
    ap.add_argument("--rps", type=float, default=1000)
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--procs", type=int, default=2)
    ap.add_argument("--offset", type=int, default=0, help="skip this many rows of the dataset")
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", type=Path, default=Path("reports/bench"))
    a = ap.parse_args()

    total = int(a.rps * a.seconds)
    rows = load_rows(a.data, total, a.offset)
    # Shard by card so each card's events stay in order inside one process.
    shards: list[list[dict]] = [[] for _ in range(a.procs)]
    for r in rows:
        shards[hash(r["card_id"]) % a.procs].append(r)
    run_id = uuid.uuid4().hex[:6]
    start_wall = time.time() + 1.0
    with mp.Pool(a.procs) as pool:
        parts = pool.map(
            _worker,
            [(a.url, s, a.rps * len(s) / len(rows), start_wall, run_id) for s in shards],
        )
    refused = next((p["refused"] for p in parts if "refused" in p), None)
    if refused:
        sys.exit(f"Load test stopped, no results saved: {refused}")
    lat = np.array([x for p in parts for x in p["lat"]])
    refused_ms = [x for p in parts for x in p["shed_ms"]]
    srv = np.array([x for p in parts for x in p["server"]])
    paths: Counter = Counter()
    decisions: Counter = Counter()
    for p in parts:
        paths.update(p["paths"])
        decisions.update(p["decisions"])
    errors = sum(p["errors"] for p in parts)
    done = len(lat)

    def pct(v, q):
        return round(float(np.percentile(v, q)), 3) if len(v) else None

    res = {
        "label": a.label,
        "target_rps": a.rps,
        "seconds": a.seconds,
        "requests": total,
        "ok": done,
        "errors": errors,
        "shed": len(refused_ms),
        "shed_ms": {"p50": pct(refused_ms, 50), "p99": pct(refused_ms, 99)},
        "client_ms": {
            "p50": pct(lat, 50),
            "p95": pct(lat, 95),
            "p99": pct(lat, 99),
            "p999": pct(lat, 99.9),
            "max": pct(lat, 100),
        },
        "server_ms": {"p50": pct(srv, 50), "p95": pct(srv, 95), "p99": pct(srv, 99), "p999": pct(srv, 99.9)},
        "paths": dict(paths),
        "fallback_rate": round(1 - paths.get("model", 0) / max(1, done - paths.get("hard_rule", 0)), 5),
        "decisions": dict(decisions),
    }
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / f"{a.label}.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
