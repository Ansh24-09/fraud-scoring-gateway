"""Load spilled audit rows back into Postgres: ``python -m gateway.reimport``.

Uses POSTGRES_DSN and LEDGER_SPILL_PATH, like the gateway, and is safe to run while the
gateway is appending and to run again after any failure. Exit codes:

    0  every row is in Postgres, or there was nothing to import
    1  could not finish; no row is lost, run it again
    2  finished, but some rows went to a rejects file

How a file is claimed: it is renamed to ``<spill>.claimed-<time>``, which is atomic, so new
appends go to a new file. A writer that opened the old file just before the rename could still
append to it, so the import then takes an exclusive lock on it. Writers hold a shared lock
while they append (see ``ledger.open_spill``), so once the import has had the lock, no more
rows can arrive. The lock is released at once, so no writer ever waits for Postgres.

Rows spilled by older versions are completed: the caller is ``unknown``, the mode ``enforce``, and the
decision gets an ID derived from its content, so importing such a file twice changes nothing. If the
table itself is that old, the import upgrades it first, as the gateway does at startup.

A claimed file is deleted only after its rows are committed and its rejects are on disk. If
the import dies before that, the next run finds the claimed file and replays all of it.
"""

from __future__ import annotations

import asyncio
import fcntl
import glob
import json
import os
import sys
import time
from itertools import islice
from pathlib import Path

import asyncpg

from .config import load_settings
from .ledger import INSERT, describe, ensure_schema, insert_args

BATCH = 500

# The row itself is at fault. Anything else (connection, permissions, missing column, full
# disk) would hit every row, so it stops the import instead. ValueError covers asyncpg's own
# DataError, raised when a value can't be encoded for its column.
BAD_ROW = (
    asyncpg.DataError,
    asyncpg.IntegrityConstraintViolationError,
    asyncpg.ProgramLimitExceededError,
    ValueError,
)


def claimed_files(spill: Path) -> list[Path]:
    return sorted(spill.parent.glob(glob.escape(spill.name) + ".claimed-*"))


def parse(line: bytes) -> tuple:
    row = json.loads(line)
    if not isinstance(row, dict):
        raise ValueError("not an object")
    args = insert_args(row)
    if row.get("caller") == "":  # Postgres refuses every other bad caller: null, not a string, or with a NUL
        raise ValueError("empty caller")
    return args


async def insert(con, rows: list[tuple[bytes, tuple]], rejects: list[bytes]) -> int:
    """Commit the rows and return how many were new. Halves a failing batch to isolate bad rows."""
    if not rows:
        return 0
    try:
        # fetchmany is atomic: it commits every row or none.
        return len(await con.fetchmany(INSERT, [args for _, args in rows]))
    except BAD_ROW:
        if len(rows) == 1:
            rejects.append(rows[0][0])
            return 0
    mid = len(rows) // 2
    return await insert(con, rows[:mid], rejects) + await insert(con, rows[mid:], rejects)


async def import_file(con, claimed: Path, rejects_path: Path) -> bool:
    """Import one claimed file, then delete it. Returns whether every row was accepted."""
    total = inserted = 0
    rejects: list[bytes] = []
    with claimed.open("rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # wait for writers that opened it before the rename
        fcntl.flock(f, fcntl.LOCK_UN)
        while lines := list(islice(f, BATCH)):
            rows = []
            for line in lines:
                try:
                    rows.append((line, parse(line)))
                except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
                    rejects.append(line)
            inserted += await insert(con, rows, rejects)
            total += len(lines)
    if rejects:
        # Named after the claimed file and overwritten, so a replay doesn't duplicate rejects.
        fd = os.open(rejects_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "wb") as out:
            out.writelines(line.rstrip(b"\n") + b"\n" for line in rejects)
            out.flush()
            os.fsync(fd)
    claimed.unlink()
    print(f"reimport: {inserted} inserted, {total - inserted - len(rejects)} already existed, {len(rejects)} rejected")
    if rejects:
        print(f"reimport: rejected rows are in {rejects_path}")
    return not rejects


async def run(dsn: str, spill: Path) -> int:
    if not spill.exists() and not claimed_files(spill):
        print(f"reimport: nothing to import, {spill} does not exist")
        return 0
    with open(f"{spill}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("reimport: another import is running", file=sys.stderr)
            return 1
        con = await asyncpg.connect(dsn, timeout=10, command_timeout=60)
        try:
            await ensure_schema(con)
            if spill.exists():
                spill.rename(f"{spill}.claimed-{time.time_ns()}")
            clean = True
            for claimed in claimed_files(spill):
                rejects = claimed.with_name(claimed.name.replace(".claimed-", ".rejected-"))
                clean &= await import_file(con, claimed, rejects)
        finally:
            con.terminate()  # nothing is left uncommitted, and close() could hang
    return 0 if clean else 2


def main() -> int:
    s = load_settings()
    if not s.postgres_dsn:
        print("reimport: POSTGRES_DSN is not set", file=sys.stderr)
        return 1
    try:
        return asyncio.run(run(s.postgres_dsn, s.ledger_spill_path))
    except Exception as e:
        print(f"reimport: stopped by {describe(e)}. No rows are lost; run it again.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
