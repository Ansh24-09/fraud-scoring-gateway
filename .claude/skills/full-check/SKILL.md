---
name: full-check
description: Run this repo's lint and FULL test suite against temporary Redis and Postgres instances, treating any skipped test as a failure. Use before committing, opening a PR or reporting that tests pass, and whenever the user asks to run all tests, check everything or verify a change. Plain `pytest -q` is not enough, because it exits 0 even when most tests skip.
---

# Full check

From the repo root, run:

```bash
bash .claude/skills/full-check/scripts/full_check.sh
```

It runs `ruff check`, `ruff format --check` and `pytest -q -rs`. It starts its own Redis and Postgres on free localhost ports and removes them afterwards, so there is nothing to start first and existing servers are not touched.

| Exit code | Meaning |
|---|---|
| 0 | Lint and format are clean, and every test ran and passed |
| 1 | Lint, format or a test failed, or a test was skipped. The `FAILED:` lines say which |
| 2 | Setup problem: a tool or server binary is missing, or a server did not start. Tests did not run |
| 129, 130, 143 | Interrupted |

## Reporting

- Report success only on exit 0, and quote the pytest summary line.
- On exit 2, say that the tests did not run and pass on the message. Don't fall back to plain `pytest`, and don't install anything without asking.
- CI runs `ruff check` but not the format check, so a format failure alone won't fail CI. Say so if it is the only failure.
- Don't get past a skip by removing the skip marker. Fix its cause: for example, "run training first" means `models/fraud_lgbm.onnx` is missing.
