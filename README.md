# Adaptive fraud-scoring gateway

A payment authorization service that answers **APPROVE / REVIEW / DECLINE** in a few milliseconds. A LightGBM model, exported to ONNX and run in-process, scores each transaction. Deterministic code owns everything a model must never own: blocklists, sanctions, hard limits, idempotency and the audit trail. When the model is slow or broken, a latency budget and a circuit breaker switch to a rules scorer, so the gateway keeps answering.

**Headline numbers** (synthetic PaySim-style data, one 4-vCPU box that also runs the load generator):

| | |
|---|---|
| Throughput, healthy | **1,500 TPS**, 0 errors, 90,000 requests |
| End-to-end latency | **p50 2.1 ms · p99 5.9 ms** · p99.9 14.5 ms (open-loop, coordinated-omission safe) |
| In-service latency | p99 **1.7 ms** |
| Model fallback rate | **0.04%** when healthy |
| Fraud model vs rules | **PR-AUC 0.900 vs 0.380**. At the same false-positive rate (0.44%), it catches **86.7% of fraud vs 38.9%**. |
| ONNX inference | 11 µs p50, 29 µs p99 per transaction, max diff vs LightGBM 2e-7 |

![Precision-recall, model vs rules](reports/pr_curve.png)

---

## Architecture

```
                        POST /v1/authorize
                                │
                ┌───────────────▼────────────────┐
                │ caller check: X-API-Key        │──missing/wrong──▶ 401
                └───────────────┬────────────────┘
                                │
                ┌───────────────▼────────────────┐
                │ idempotency: txn_id (SET NX)   │──replay──▶ stored decision
                └───────────────┬────────────────┘
                                │
                ┌───────────────▼────────────────┐
                │ hard checks: blocklists,       │──hit──▶ DECLINE (hard_rule)
                │ sanctions, amount cap          │
                └───────────────┬────────────────┘
                                │  budget 4 ms, breaker
                ┌───────────────▼────────────────┐
                │ velocity features: 1 Lua call  │──down──▶ request-only rules (degraded)
                │ sliding windows in Redis       │
                └───────────────┬────────────────┘
                                │
                ┌───────────────▼────────────────┐
                │ hard velocity cap              │──hit──▶ DECLINE (hard_rule)
                └───────────────┬────────────────┘
                                │  budget 3 ms, breaker
                ┌───────────────▼────────────────┐
                │ LightGBM → ONNX, in-process    │──slow/open──▶ rules score (rules_fallback)
                └───────────────┬────────────────┘
                                │
                     thresholds → APPROVE / REVIEW / DECLINE
                                │
                ┌───────────────▼────────────────┐
                │ audit ledger: async batches to │  never on the hot path
                │ Postgres, spill to disk        │
                └────────────────────────────────┘
```

| Piece | File | What it does |
|---|---|---|
| API | `gateway/app.py` | FastAPI app, idempotency, `/healthz`, `/metrics`, `/admin/chaos` |
| Caller keys | `gateway/apikey.py` | Creates an API key and its `API_KEYS` entry |
| Overload limit | `gateway/admission.py` | Refuses requests past the concurrency limit |
| Pipeline | `gateway/pipeline.py` | Runs the stages above, with budgets and fallbacks |
| Features | `gateway/features.py` | 16 features. An online Redis Lua version and an offline Python version share one definition. |
| Rules | `gateway/rules.py` | Hard policy checks, plus the fallback and baseline scorer |
| Model | `gateway/scorer.py` | ONNX Runtime, in two modes: inline or a thread pool with a hard timeout |
| Breaker | `gateway/breaker.py` | Failure-rate circuit breaker (closed / open / half-open) |
| Idempotency | `gateway/idempotency.py` | One decision per caller and `txn_id`, with a body fingerprint, a budget and a breaker |
| Ledger | `gateway/ledger.py` | Batched, append-only Postgres audit log |
| Training | `training/` | Data simulator, feature replay, LightGBM, ONNX export, report |
| Benchmarks | `bench/` | Open-loop multi-process load generator, chart |

## Before real payments

The model has only seen simulated payments, so start in **watch mode**: `GATEWAY_MODE=watch` answers `APPROVE` to everything, returns the real decision as `would_decide`, and records it. [docs/deploy.md](docs/deploy.md) sets this up on a server with HTTPS, and [docs/operations.md](docs/operations.md) covers backups and alerts.

| Command | What it does |
|---|---|
| `python -m gateway.outcomes FILE.csv` | Loads what payments turned out to be: `caller,txn_id,outcome,source,time` |
| `python -m gateway.evaluate` | Precision, recall and false-positive rate against those outcomes, with confidence intervals |
| `python -m gateway.drift` | How far recent traffic is from the training data (PSI). On real payments, drift is expected at first |
| `python -m training.reference` | Makes the profile that `gateway.drift` compares with. Run it after each training |
| `python -m gateway.challenger X.onnx` | Checks a second model. With `CHALLENGER_MODEL_PATH` it then scores next to the live one, without affecting decisions |

Callers must treat every answer other than 200, and a timeout, as "carry on with the payment" while the gateway only watches. Decide one thing before `GATEWAY_MODE=enforce`: when Redis is down, the rules that take over approve a domestic online charge of 9,999 at a high-risk merchant (score 0.27).

## Design decisions

**What the model owns and what code owns.** The model scores patterns that rules express badly, such as many weak signals together (a new merchant, plus a high-risk category, plus an amount spike, plus a burst at that merchant). Code owns anything with a correctness or legal guarantee. Blocklists, sanctioned countries, the absolute amount cap and an extreme velocity cap decline *before* the model runs, and the model cannot override them. Idempotency and the ledger never depend on the model.

**One round trip for features.** All velocity features come from one Lua script: it trims the windows, computes counts and sums over 1 minute, 1 hour and 24 hours, counts distinct merchants and checks whether the merchant is new, then appends the event. It keeps a card's newest 1,000 transactions, because it reads them all each time, and it refuses to run when Redis is full (this needs Redis 7). A call that misses its budget is left to finish in the background, because cancelling it would drop the connection and make the next request late too. Connections are opened and the script is loaded at startup for the same reason. The script is atomic, so concurrent requests on the same card can't race. The card's window member includes `txn_id`, so a network retry re-adds the same member instead of counting the transaction twice, and a transaction that is scored again leaves its own entry out.

**One decision per transaction, unless Redis is down.** Idempotency is keyed on the caller and `txn_id`, so callers can't use up or replay each other's IDs. An `Idempotency-Key` header is an extra check and can't be used to get a transaction scored again. If the idempotency store is slow or down, the gateway keeps answering without duplicate protection. During that time a retry may be scored twice, and the ledger keeps both decisions. `fraud_idempotency_skipped_total` counts these requests.

**The caller's clock isn't trusted.** The velocity windows run on the server's clock. If they ran on the client's `ts`, each transaction dated just before the last one would see no history. The `ts` that was sent goes into the ledger. Only with `MAX_EVENT_AGE_S=off`, for replaying old data, do the windows use it, and then one fast clock could delete history that other cards still need. A `ts` more than 5 minutes ahead of the server is refused, and trimming lags the windows by the same margin. A `ts` more than `MAX_EVENT_AGE_S` old (5 minutes by default) is refused too. A late retry of a transaction that was already decided still gets its stored decision. Both get a 422. The load test replays data from January 2026, so it needs `MAX_EVENT_AGE_S=off`; `bench/serve.sh` sets that. Don't turn the limit off in production.

**No training/serving skew.** Training builds features by replaying transactions through `ReferenceFeatureState`, a plain Python version of the exact window rules. `tests/test_features_parity.py` replays the same events through Redis and asserts both versions agree on every feature.

**Latency budgets and a rate-based breaker.** Each stage has its own budget. A slow call falls back on its own, and a dependency that is truly sick trips the breaker, after which it costs nothing on the hot path. The first breaker counted failures ("20 in 5 s"). At 1,500 TPS, a harmless 0.5% timeout rate kept it flapping and sent **95%** of traffic to the fallback. It now trips on failure *rate* (50% over at least 50 calls in a rolling 10 s), and the healthy fallback rate is 0.04%. (The run behind the 95% is not saved in `reports/`.)

**Inline inference vs. a thread pool.** Running ONNX on a thread pool gives a hard timeout, but at 1,500 TPS the thread hop and event-loop wake-up cost far more than the 11 µs inference. Under load that produced 59% timeouts (that run is not saved in `reports/` either). The default is now `MODEL_EXECUTION=inline`: inference runs on the event loop, and a call over budget still counts toward the breaker. The cost is that a model that suddenly turns slow blocks the loop until the breaker opens. The chaos run below shows this: p99 jumps to 78 ms for that window. `MODEL_EXECUTION=thread` bounds every call instead, for heavier models.

**Thresholds come from validation, not guesses.** REVIEW (step-up authentication such as 3-D Secure) is set at a 1% false-positive rate and DECLINE at 0.1%, both on a validation window. They are stored in `models/fraud_lgbm.json` next to the model. The gateway refuses to load a model whose feature list differs from the code's.

**Overload is refused, not queued.** Past its capacity a worker would queue, and every request would wait for seconds. Each worker makes at most `MAX_CONCURRENT_REQUESTS` decisions at a time and answers the rest with a 503 and `Retry-After: 1`, before reading the body. No decision is made or stored for a refused request, so callers must retry it or apply their own default. The caller's key is checked first, and a slot is taken only once the body has arrived, so slow uploads can't block other callers. `fraud_shed_total` counts refusals. A higher limit rides out longer bursts but makes everyone wait longer in an overload, which also pushes feature calls past their budget. The default of 16 comes from load tests on 4-vCPU GitHub Linux runners: past capacity it answered more requests than 32 did, and faster, and below capacity it refused about as few. Test it again on your own hardware.

**The ledger is off the hot path.** Decisions are queued in memory and written to Postgres in batches with `ON CONFLICT DO NOTHING`. If the queue fills, Postgres fails or hangs, or shutdown runs out of time, rows spill to a JSONL file instead of being lost. `python -m gateway.reimport` loads that file back into Postgres (see [Re-importing spilled rows](#re-importing-spilled-rows)); nothing runs it automatically. If the file can't be written either, `fraud_ledger_dropped_total` counts the lost rows. In production this would be an outbox table or a Kafka topic.

## Model results

Time-based split of 402k simulated transactions (1.2% fraud). Day 1 (13k) is dropped because it has no velocity history, which leaves 389k: train on days 2–19 (241k), validate on days 20–22 (40k), test on the last 8 days (107k). A random split would leak each card's future velocity into training.

| Held-out test | LightGBM | Rules baseline |
|---|---|---|
| PR-AUC | **0.900** | 0.380 |
| ROC-AUC | 0.994 | 0.902 |
| Recall at the same FPR (0.44%) | **86.7%** (precision 70.8%) | 38.9% (precision 52.1%) |
| DECLINE operating point | recall 80.9%, precision 89.4%, FPR 0.12% | recall 12.4%, precision 77.0%, FPR 0.05% |

For the "same FPR" row, the model's cut-off was chosen on the test set to match the rules' false-positive rate. The gateway's own thresholds come from the validation days.

Recall by fraud pattern, each scorer at its own REVIEW threshold. The false-positive rates differ (0.89% for the model, 0.44% for the rules), so this is not a like-for-like comparison:

| Scenario | Model | Rules | n |
|---|---|---|---|
| Card testing (tiny charges, then a cash-out) | 96.4% | 49.0% | 606 |
| Account takeover (large, new, high-risk, often abroad) | 89.7% | 27.7% | 242 |
| Merchant breach (many cards, one merchant, one hour) | 83.9% | 33.4% | 422 |
| Stealth (one mildly unusual charge) | 51.9% | 0.0% | 27 |

The most important features by gain are `merch_cnt_1h`, `card_distinct_merch_1h`, `is_new_merchant`, `is_foreign`, `card_cnt_1m` and `secs_since_last`. All except `is_foreign`, which comes from the request itself, are velocity features, which is why the online feature store matters. Full output is in `reports/training_metrics.json`.

## Load test results

`bench/loadtest.py` is an **open-loop** generator. It sends at a fixed rate whether or not the server keeps up, and it measures latency from each request's *scheduled* time, so server stalls show up in the percentiles instead of being hidden (coordinated omission). It replays the dataset in event-time order and shards by card, so velocity windows fill the way they would in production.

Setup: 2 uvicorn workers, Redis, Postgres ledger and the load generator, all on one 4-vCPU container.

![Latency by scenario](reports/latency.png)

| Scenario | Requests | Errors | p50 | p99 | p99.9 | In-service p99 | Fallback rate |
|---|---|---|---|---|---|---|---|
| 1,500 TPS healthy | 90,000 | 0 | 2.1 ms | 5.9 ms | 14.5 ms | 1.7 ms | 0.04% |
| 1,000 TPS, 3% of model calls +50 ms (thread mode) | 30,000 | 0 | 2.7 ms | 8.2 ms | 17.6 ms | 4.5 ms | 17.6% |
| 1,000 TPS, model always +5 ms (inline mode) | 30,000 | 0 | 1.7 ms | 78.3 ms | 302.2 ms | 2.6 ms | 99.6% |
| 2,500 TPS overload | 75,000 | 872 | 7.4 ms | 1,054 ms | 1,993 ms | 36.3 ms | 63.3% |

Each row is one run, saved in `reports/bench/`. They were recorded on 2026-12-18, before caller authentication, the overload limit and the later changes to idempotency, the ledger and feature timeouts, and have not been repeated on this setup since.

What these show:

* **Healthy:** the p99 stays inside a 10 ms budget at 1,500 TPS. The p99.9 (14.5 ms) does not, and on this shared box most of the gap is the client and the server competing for CPU. In-service p99.9 is 3.3 ms.
* **Spiky model (thread mode):** 50 ms spikes never reach the client, because the 3 ms budget cuts them off. The 17.6% fallback rate is higher than the 3% of injected spikes, because under load some healthy calls also miss the 3 ms budget on the thread hop. That cost is why inline is the default.
* **Model always slow (inline mode):** the breaker opens after about 50 calls and the rules take over (99.6% of requests, including 0.3% on request-only rules because the feature call was late or its breaker was open). The p99 of 78 ms comes from the calls that blocked the loop before the breaker opened, and from half-open probes. This is the trade-off for inline mode.
* **Overload:** at 2,500 TPS this box is saturated. There are no saved runs between 1,500 and 2,500 TPS, so the exact limit is unknown. Redis calls blow their budget, the feature breaker opens and requests are served by request-only rules (`degraded`) rather than failing outright. 872 requests (1.2%) still failed; the latency percentiles and the fallback rate cover only the requests that succeeded. The gateway has since gained a [concurrency limit](#design-decisions) that refuses extra requests early, so this row doesn't describe the current behaviour. The next step would be more workers on separate cores.

## Run it

```bash
pip install -r requirements-dev.txt

# 1. Data and model
python -m training.simulate            # writes data/transactions.csv (402k rows)
python -m training.train               # writes models/fraud_lgbm.onnx, reports/

# 2. Create a key. This prints the key once, and its API_KEYS entry.
python -m gateway.apikey demo
export API_KEYS='demo:<sha256 from the output>'   # for the gateway
export API_KEY='<key from the output>'            # for the commands below, in the terminal that runs them

# 3. Full stack: gateway, Redis, Postgres, Prometheus, Grafana
ADMIN_TOKEN=change-me docker compose up --build   # leave ADMIN_TOKEN out to disable /admin/chaos
# Grafana: http://localhost:3000 (dashboard "Fraud-scoring gateway")

curl -s localhost:8000/v1/authorize -H "x-api-key: $API_KEY" -H 'content-type: application/json' -d '{
  "txn_id":"demo-'$(date +%s)'","card_id":"c000042","merchant_id":"m00007","amount":42.5,
  "mcc":1,"country":"IN","card_country":"IN","channel":"pos","ts":'$(date +%s)'}'

# 4. Load test against a running gateway. It reads the key from API_KEY.
# The dataset is old, so start the stack with: MAX_EVENT_AGE_S=off docker compose up --build
python -m bench.loadtest --rps 1500 --seconds 60 --procs 2 --label my_run

# Inject model latency (demonstrates the budget and the breaker)
curl -X POST localhost:8000/admin/chaos -H 'x-admin-token: change-me' \
     -H 'content-type: application/json' -d '{"delay_ms": 20, "probability": 0.1}'
```

Without Docker, start `redis-server` and run `bench/serve.sh`. It listens on 127.0.0.1 only, accepts old events, and needs no key unless `API_KEYS` is set. If `POSTGRES_DSN` is unset, the ledger stays in memory.

**Tests:** `pytest -q` needs Redis on localhost:6379 (it uses DB 15). Set `TEST_POSTGRES_DSN` to include the Postgres tests. CI runs both on every push.

### Re-importing spilled rows

When Postgres is healthy again, run this with the gateway's `POSTGRES_DSN` and `LEDGER_SPILL_PATH`, on the machine (or in the container) that has the spill file:

```bash
python -m gateway.reimport
docker compose exec gateway python -m gateway.reimport   # with Docker
```

It is safe while the gateway is running, and safe to repeat: rows already in Postgres are counted, not duplicated. It renames the spill file to `<spill>.claimed-<time>` and deletes that only after its rows are committed, so after a crash, run it again and it picks up where the files were left. Rows that are malformed or that Postgres refuses go to `<spill>.rejected-<time>`; to retry them, fix them and append them to the spill file. These files contain card IDs, like the spill file itself.

Exit codes: `0` everything imported or nothing to import, `1` could not finish (run it again), `2` finished with rejected rows.

## Authentication

Callers of `/v1/authorize` send their key in an `X-API-Key` header. A missing or wrong key gets a 401 before the body is read. The gateway stores only SHA-256 hashes, so its configuration doesn't reveal the keys.

* **Create a key:** `python -m gateway.apikey checkout` prints a new key once, plus its `API_KEYS` entry. Give the key to the caller; it can't be recovered later.
* **Configure:** set `API_KEYS` to a comma-separated list of `name:sha256hex` entries and restart the gateway. The name identifies the caller in the metrics and the audit ledger, and `txn_id`s are separate per name, so renaming a caller starts a new set of IDs. `anonymous` and `unknown` are reserved. A malformed entry stops the gateway from starting.
* **Rotate:** create a second key with the same name, add its entry next to the old one and restart. Move the caller to the new key, then remove the old entry and restart again.
* **Run without keys:** `ALLOW_ANONYMOUS=true` turns authentication off, for local development and benchmarks only. The gateway refuses to start if both settings are used, or neither.

`/healthz` and `/metrics` need no key, so that health probes and Prometheus work without one. `/healthz` only says that the gateway answers. `/metrics` shows caller names, so don't expose it publicly. `/admin/status` (mode, model, thresholds, breakers) and `/admin/chaos` need the `X-Admin-Token` header, and nobody gets in without a configured `ADMIN_TOKEN`. `/docs` and `/openapi.json` are off unless `ENABLE_DOCS=true`.

Keys travel in a header, and the gateway itself speaks plain HTTP. Anywhere outside localhost, put TLS in front of it.

`fraud_auth_failures_total{reason}` counts refused requests and `fraud_caller_requests_total{caller}` counts requests per caller.

### Upgrading an older audit ledger

The first start brings `auth_ledger` up to date: it adds `caller`, `mode` and `decision_id`. Rows from before get the caller `unknown`, the mode `enforce` and an ID made from their content.

* The table is rewritten and locked meanwhile (16 to 18 seconds for a million rows on a laptop). Have free disk space for a second copy of it. The gateway keeps answering, and audit rows go to the spill file.
* Gateways still running the old version can't write to the upgraded table. They spill every row, and they ignore `GATEWAY_MODE`. Once they are gone, run `python -m gateway.reimport` wherever a spill file was written.
* Coming from a version without callers, a retry that spans the upgrade is scored again, for up to 24 hours.
* If the upgrade fails, nothing is changed, the gateway logs why, and audit rows spill until it is restarted or `python -m gateway.reimport` succeeds.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `API_KEYS` | unset | Callers allowed to use `/v1/authorize`, as comma-separated `name:sha256hex`; see [Authentication](#authentication) |
| `ALLOW_ANONYMOUS` | `false` | `true` turns authentication off, for local use only; can't be combined with `API_KEYS` |
| `GATEWAY_MODE` | `enforce` | `watch` answers `APPROVE` to everything and only records. `docker-compose.prod.yml` defaults to `watch` |
| `RATE_LIMIT_RPS` / `RATE_LIMIT_BURST` | off / one second's worth | Per caller and per worker; further requests get a 429 |
| `MAX_BODY_BYTES` / `BODY_TIMEOUT_S` | 16384 / 5 | Larger bodies get a 413, slower ones a 408 |
| `CARD_NUMBER_FIELDS` | all four | Which of `card_id,txn_id,merchant_id,idempotency_key` are refused (422) if they look like a real card number; `off` for none. About 1 in 10 all-digit `card_id`s of 13 to 19 digits is refused by mistake |
| `ENABLE_DOCS` | `false` | `true` serves `/docs`, `/redoc` and `/openapi.json` |
| `CHALLENGER_MODEL_PATH` | unset | A second ONNX model to score next to the live one |
| `REDIS_URL` | `redis://localhost:6379/0` | Feature store, and idempotency keys unless the next one is set |
| `IDEMPOTENCY_REDIS_URL` | unset (uses `REDIS_URL`) | Separate Redis for idempotency keys |
| `POSTGRES_DSN` | unset (in-memory ledger) | Audit ledger |
| `LEDGER_SPILL_PATH` | `ledger_spill.jsonl` | Where rows go when Postgres can't take them; its directory must be writable |
| `FEATURE_BUDGET_MS` / `MODEL_BUDGET_MS` | 4 / 3 | Per-stage latency budgets |
| `IDEMPOTENCY_BUDGET_MS` | 20 | Budget for each idempotency call |
| `MAX_CLOCK_SKEW_S` | 300 | How far ahead of the server `ts` may be |
| `MAX_EVENT_AGE_S` | 300 | How old `ts` may be; `off` removes the limit, for replaying old data |
| `MAX_CONCURRENT_REQUESTS` | 16 | Decisions one worker makes at a time; further requests get a 503 |
| `MODEL_EXECUTION` | `inline` | `inline` or `thread` (hard timeout) |
| `DECLINE_THRESHOLD` / `REVIEW_THRESHOLD` | from model metadata | Override the trained operating points |
| `HARD_AMOUNT_LIMIT`, `HARD_VELOCITY_1M` | 10000, 10 | Deterministic caps |
| `SANCTIONED_COUNTRIES`, `BLOCKED_CARDS`, `BLOCKED_MERCHANTS` | `KP,IR,SY,CU`, empty, empty | Comma-separated lists |
| `BREAKER_FAILURE_RATE`, `BREAKER_MIN_CALLS`, `BREAKER_WINDOW_S`, `BREAKER_COOLDOWN_S` | 0.5, 50, 10, 2 | Breaker tuning |
| `CHAOS_DELAY_MS`, `CHAOS_PROBABILITY` | 0, 0 | Inject model latency in every worker at startup |
| `ADMIN_TOKEN` | unset (admin pages disabled) | Guards `/admin/status` and `/admin/chaos` |
| `ORT_DISABLE_TELEMETRY` | `1` | Stops ONNX Runtime uploading usage events to Microsoft, which its official builds do by default |

## Limitations and next steps

* **The data is synthetic.** The simulator (`training/simulate.py`) models four fraud patterns plus legitimate travel and occasional big purchases. Real data is messier, so treat the model metrics as proof the pipeline works, not as production accuracy. `train.py --data` takes a real CSV with the same columns.
* **One machine.** The load generator shares the CPU with the server. Separate machines would give cleaner tail numbers.
* **Caller keys are basic.** Every key has the same rights, the optional rate limit is per worker, and adding or removing a key needs a restart. The velocity windows are shared on purpose, because fraud on a card shows up across callers, so one caller's traffic can affect another's decisions on the same card.
* **Redis Cluster.** Card keys use hash tags, but the merchant window sits in a separate key. On a cluster it would need its own call or a co-located merchant shard.
* **Explanations.** The reason codes are rule hits. Per-decision SHAP values (TreeSHAP is cheap for this model size) would give better reason codes for disputes.
* **Model rollout.** A candidate model can score next to the live one. The next step would be a canary by card hash.
