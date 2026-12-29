# Fraud-scoring gateway

FastAPI service that answers APPROVE / REVIEW / DECLINE for card payments in a few milliseconds. `README.md` has the architecture, design rationale, benchmark results and env var table; read it before changing the pipeline, and update it when behaviour or defaults change.

## Commands

Activate the venv first (`source .venv/bin/activate`); `bench/serve.sh` needs `uvicorn` on PATH.

```bash
ruff check .                             # lint, runs in CI
ruff format .                            # the repo is ruff-formatted, but CI doesn't check it
pytest -q                                # needs Redis on localhost:6379
pytest -q tests/test_features_parity.py  # one file
bench/serve.sh                           # run locally, needs Redis
docker compose up --build                # full stack with Postgres, Prometheus, Grafana
```

- **Skipped tests are not a pass.** Without Redis most tests skip and pytest still exits 0. The Postgres tests also need `TEST_POSTGRES_DSN`. `.claude/skills/full-check/scripts/full_check.sh` starts temporary servers, runs lint and every test, and fails on any skip; use it before calling a change done.
- Tests flush Redis DB 15, or whatever `TEST_REDIS_URL` points to. Never point it at a DB with data you need.
- If `redis-server` or Postgres isn't on PATH, look in `.stack/bin` (local and untracked, so it may not exist).

## Rules to keep

- **Hard checks come first.** Blocklists, sanctions, the amount cap and the velocity cap decline before the model runs. The model must never override them.
- **Authentication fails closed.** The gateway must refuse to start without `API_KEYS` or an explicit `ALLOW_ANONYMOUS=true`. Don't add a default key or default anonymous access to the code, `Dockerfile` or `docker-compose.yml`; only `bench/serve.sh`, which binds 127.0.0.1, may default to anonymous. Never log or commit a key.
- **Old events are refused by default** (`MAX_EVENT_AGE_S`), because back-dating dodges the velocity checks. The dataset is from January 2026, so load tests need `MAX_EVENT_AGE_S=off`; `bench/serve.sh` sets it. Don't loosen the default to make a replay work.
- **ONNX Runtime's telemetry stays off.** `gateway/__init__.py` sets `ORT_DISABLE_TELEMETRY` before `onnxruntime` is imported. A script outside `gateway/` and `training/` must import `gateway` first.
- **Watch mode blocks nobody.** Only `mode.answer()` changes what callers see; the ledger and metrics keep the real decision with its mode. `docker-compose.prod.yml` defaults to `watch`, and that must stay so until the model has proved itself on real outcomes.
- **Never store, log or echo a card number.** Check any new stored ID in `cardnumbers.py`, and never log database error messages, which can quote rows.
- **New routes that take a body use `AuthenticatedRoute` or `AdminRoute`**, which check access before reading the body and limit it.
- **Live velocity uses the server's clock**, never the caller's `ts`, or callers can hide from it. Only a replay (`MAX_EVENT_AGE_S=off`) uses `ts`.
- **The challenger model stays off the hot path** and never affects a decision.
- **Features have two implementations** in `gateway/features.py`: `VELOCITY_LUA` (online) and `ReferenceFeatureState` (training). Change both together and keep the parity test passing.
- **Changing `FEATURE_NAMES` requires retraining.** The gateway refuses to start if the list differs from the one in `models/fraud_lgbm.json`. Order matters: the first six features come from the request alone, and `request_only_row` sets everything after them to NaN when Redis is down.
- **Velocity stays one atomic Lua call.** Don't add Redis round trips to it. Don't cancel a late call either (`_row_within_budget`): redis-py would drop the connection and the next request would be late too. `txn_id` stays in the card and merchant window members so that retries don't double-count, and the script leaves a transaction's own entry out.
- **Nothing slow on the hot path.** The default `MODEL_EXECUTION=inline` runs ONNX on the event loop, so any blocking call in `authorize` or `decide` stalls every request in that worker. Ledger writes stay in the background task.
- **A transaction is a caller plus its `txn_id`.** Use `schemas.scoped_id()` for anything in Redis that contains a `txn_id`. The ledger, API and responses keep the raw ID, with `caller` as its own column. Card and merchant windows stay shared between callers.
- **Overload is refused early.** `gateway/admission.py` answers 503 past `MAX_CONCURRENT_REQUESTS` per worker. Keep the check before the body is read, and take the slot only after it has arrived, or slow uploads could block every caller. The load test reports these as `shed`, not as errors.
- **Dependencies fail soft.** A slow or broken model falls back to rules (`rules_fallback`); a feature store failure gives `degraded`; an idempotency failure means deciding without duplicate protection. Every allowed breaker call must end in `record_success`, `record_failure` or `release`. New dependency calls in the pipeline need a latency budget, a breaker and a `FALLBACKS` metric label.
- **Breakers trip on failure rate, not count.** A count-based breaker flapped at 1,500 TPS and sent 95% of traffic to the fallback.
- **Idempotency is keyed on the caller and `txn_id`**, never on the `Idempotency-Key` header alone, or callers could get a transaction rescored.
- **Ledger rows are written, spilled or counted as dropped**, including at shutdown. `record()` must never raise. Open the spill file only through `open_spill()`: its lock is what lets `python -m gateway.reimport` claim the file without losing rows.
- **Redis runs with `noeviction`.** Evicting velocity keys silently hides fraud.
- **Ledger schema creation keeps its advisory lock**, because several workers start at once. `CREATE TABLE IF NOT EXISTS` won't alter an existing table, so column changes need a migration: extend `UPGRADE` and `UP_TO_DATE` in `ledger.py`, and test against the old schemas in `tests/test_ledger_caller.py` and `tests/test_ledger_decisions.py`. A row is one `decision_id`; `derived_decision_id()` and `UPGRADE` must agree. Keep the constraint name `auth_ledger_txn`: it stops old gateways from recreating their index.
- **Split training data by time, never randomly.** A random split leaks future velocity.

## Retraining

```bash
python -m training.simulate   # writes data/transactions.csv (gitignored)
python -m training.train      # overwrites models/ and reports/ in place
python -m training.reference  # then this, or gateway.drift refuses the new model
```

- `models/fraud_lgbm.onnx` and `models/fraud_lgbm.json` are a pair (the JSON holds the version, feature list and thresholds). Commit them together.
- Training overwrites the committed model, so don't run it just to check something. Use `--out` and `--report` to write elsewhere.
- `rule_score` is both the live fallback and the baseline in the reports. Changing it changes production behaviour and the README comparison.

## Conventions

- CI also builds the image and runs `deploy/caddy/verify.py` against the whole production setup. The Python version is set in the `Dockerfile`, the workflows and the lock files; change them together.
- Runtime settings go in `gateway/config.py`, read from env vars. Add new ones to the README table.
- `requirements.txt` is serving only (it is what the Docker image installs). Training, test and lint packages go in `requirements-dev.txt`. Edit `requirements*.in` and recompile the hashed `.txt` lock files; never edit those by hand.
- Don't edit benchmark or model numbers in the README by hand; rerun `bench/loadtest.py` or training and quote the output.
