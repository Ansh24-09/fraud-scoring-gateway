"""Create an API key for a caller: ``python -m gateway.apikey NAME``.

Prints the key, which is not stored anywhere, and the entry to add to API_KEYS.
"""

from __future__ import annotations

import argparse
import os
import secrets
from hashlib import sha256

# The Docker image sets this, and the metrics would then need the directory, which only the gateway makes.
os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)

from .auth import NAME, RESERVED_NAMES  # noqa: E402


def caller_name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("use only letters, digits, '.', '_' and '-'")
    if value in RESERVED_NAMES:
        raise argparse.ArgumentTypeError(f"{value!r} is a reserved name")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m gateway.apikey", description="Create an API key for a caller.")
    parser.add_argument("name", type=caller_name, help="caller name, shown in the metrics and the audit ledger")
    name = parser.parse_args().name
    key = secrets.token_urlsafe(32)
    print(f"Key (give it to the caller; it can't be shown again):\n  {key}")
    print(f"Entry for API_KEYS:\n  {name}:{sha256(key.encode()).hexdigest()}")


if __name__ == "__main__":
    main()
