"""What the commands that read the ledger share: connecting, reporting errors and statistics.

They run by hand or from a scheduler, next to the gateway but never in it.
"""

from __future__ import annotations

import asyncio
import math
import sys
from collections.abc import Awaitable, Callable

from .config import load_settings
from .ledger import describe


class CommandError(Exception):
    """A message that is safe to print."""


def run(name: str, work: Callable[..., Awaitable[int]], *, read_only: bool) -> int:
    """Call ``work(connection, settings)`` and return the exit code."""

    async def go() -> int:
        import asyncpg

        s = load_settings()
        if not s.postgres_dsn:
            raise CommandError("POSTGRES_DSN is not set")
        # The jit and parallel workers would take CPU from a gateway on the same machine.
        options = {"jit": "off", "max_parallel_workers_per_gather": "0"}
        if read_only:
            options["default_transaction_read_only"] = "on"
        con = await asyncpg.connect(s.postgres_dsn, timeout=10, server_settings=options)
        try:
            return await work(con, s)
        finally:
            con.terminate()

    try:
        return asyncio.run(go())
    except CommandError as e:
        print(f"{name}: {e}", file=sys.stderr)
    except Exception as e:
        print(f"{name}: stopped by {describe(e)}", file=sys.stderr)
    return 1


async def table_exists(con, table: str) -> bool:
    return await con.fetchval("SELECT to_regclass($1) IS NOT NULL", table)


async def require_ledger(con) -> None:
    from .ledger import UP_TO_DATE

    if not await table_exists(con, "auth_ledger"):
        raise CommandError("there is no auth_ledger table yet; the gateway creates it when it starts")
    if not await con.fetchval(UP_TO_DATE):
        raise CommandError("auth_ledger is from an older version; the gateway upgrades it when it starts")


def wilson(hits: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """95% confidence interval of a share. Unlike the textbook one it holds for small n and shares near 0 or 1."""
    if n == 0:
        return 0.0, 1.0
    p, zz = hits / n, z * z / n
    centre = p + zz / 2
    half = z * math.sqrt(p * (1 - p) / n + zz / (4 * n))
    return max(0.0, (centre - half) / (1 + zz)), min(1.0, (centre + half) / (1 + zz))
