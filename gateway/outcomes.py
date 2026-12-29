"""Record what transactions turned out to be: ``python -m gateway.outcomes FILE.csv``.

The file has a header and these columns, in any order; others are ignored:

    caller    the caller's name in API_KEYS
    txn_id    the ID the caller sent
    outcome   fraud, legitimate or chargeback
    source    who says so, for example bank or support
    time      when it was confirmed: ISO 8601 with a time zone, or unix seconds

Rows are only ever added. To correct an outcome, load a row for the same transaction with a later
``time``: the latest one counts, whichever order files are loaded in, and the earlier ones stay as
history. Loading a file twice changes nothing. An outcome belongs to the transaction, not to one of
its decisions.

Messages name lines, never their content. Exit codes: 0 all loaded, 1 could not finish (run it again),
2 finished, but some lines were refused.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from .offline import CommandError, run
from .schemas import ID_PATTERN

OUTCOMES = ("fraud", "legitimate", "chargeback")
COLUMNS = ("caller", "txn_id", "outcome", "source", "time")
ID = re.compile(ID_PATTERN[:-1] + r"\Z")  # "$" would allow a trailing newline
BATCH = 1_000
MAX_LINES_SHOWN = 20
SCHEMA_LOCK_ID = 0x66726177

SCHEMA = """
CREATE TABLE IF NOT EXISTS txn_outcomes (
    id           BIGSERIAL PRIMARY KEY,
    caller       TEXT        NOT NULL,
    txn_id       TEXT        NOT NULL,
    outcome      TEXT        NOT NULL,
    source       TEXT        NOT NULL,
    confirmed_at TIMESTAMPTZ NOT NULL,
    loaded_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (caller, txn_id, confirmed_at, source, outcome)
);
"""
INSERT = """
INSERT INTO txn_outcomes (caller, txn_id, outcome, source, confirmed_at)
SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::timestamptz[])
ON CONFLICT DO NOTHING RETURNING 1
"""
# The outcome that counts for each transaction. At the same time, the one loaded last.
CURRENT = """
SELECT DISTINCT ON (caller, txn_id) caller, txn_id, outcome, confirmed_at
FROM txn_outcomes ORDER BY caller, txn_id, confirmed_at DESC, id DESC
"""


def parse_time(raw: str) -> datetime:
    try:
        t = datetime.fromtimestamp(float(raw), UTC)
    except (ValueError, OverflowError, OSError):
        try:
            t = datetime.fromisoformat(raw)
        except ValueError:
            raise ValueError("time is neither ISO 8601 nor unix seconds") from None
    if t.tzinfo is None:
        raise ValueError("time has no time zone")
    if not datetime(2000, 1, 1, tzinfo=UTC) <= t:
        raise ValueError("time is before the year 2000")
    if t.timestamp() > time.time() + 300:
        raise ValueError("time is in the future")  # it would outrank every later correction
    return t


def parse(row: dict) -> tuple:
    caller, txn_id, outcome, source, when = ((row.get(c) or "").strip() for c in COLUMNS)
    if not ID.match(caller):
        raise ValueError("caller is missing or not a caller name")
    if not ID.match(txn_id) or len(txn_id) > 64:
        raise ValueError("txn_id is missing or not a transaction ID")
    if outcome.lower() not in OUTCOMES:
        raise ValueError(f"outcome is not one of {', '.join(OUTCOMES)}")
    if not source or len(source) > 64 or not source.isprintable():
        raise ValueError("source is missing, too long or not plain text")
    return caller, txn_id, outcome.lower(), source, parse_time(when)


async def load(con, path: Path) -> int:
    async with con.transaction():
        await con.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_ID)
        await con.execute(SCHEMA)
    added = known = 0
    outcomes: Counter = Counter()
    refused: list[tuple[int, str]] = []
    with path.open(newline="", encoding="utf-8-sig") as f:  # -sig: Excel starts its files with a BOM
        reader = csv.DictReader(f)
        if missing := set(COLUMNS) - set(reader.fieldnames or ()):
            raise CommandError(f"the header lacks {', '.join(sorted(missing))}")
        while lines := [(reader.line_num, row) for row in islice(reader, BATCH)]:
            rows = []
            for number, row in lines:
                try:
                    rows.append(parse(row))
                except ValueError as e:
                    refused.append((number, str(e)))
            if rows:
                new = len(await con.fetch(INSERT, *map(list, zip(*rows, strict=True))))
                added, known = added + new, known + len(rows) - new
                outcomes.update(r[2] for r in rows)
    print(f"outcomes: {added} added, {known} already known, {len(refused)} refused")
    print("outcomes: in the file: " + ", ".join(f"{outcomes[o]} {o}" for o in OUTCOMES))
    for number, why in refused[:MAX_LINES_SHOWN]:
        print(f"outcomes: line {number} refused: {why}", file=sys.stderr)
    if len(refused) > MAX_LINES_SHOWN:
        print(f"outcomes: and {len(refused) - MAX_LINES_SHOWN} more", file=sys.stderr)
    return 2 if refused else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m gateway.outcomes", description=__doc__.split("\n")[0])
    ap.add_argument("file", type=Path)
    a = ap.parse_args(argv)

    async def work(con, _settings) -> int:
        try:
            return await load(con, a.file)
        except (OSError, UnicodeDecodeError, csv.Error) as e:
            raise CommandError(f"cannot read the file ({type(e).__name__})") from None

    return run("outcomes", work, read_only=False)


if __name__ == "__main__":
    sys.exit(main())
