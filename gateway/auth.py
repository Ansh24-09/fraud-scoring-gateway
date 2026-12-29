"""Caller authentication for /v1/authorize.

Keys are long random strings (``python -m gateway.apikey``), so a plain SHA-256 is enough to
store them, and looking the digest up in a dict leaks nothing useful through timing.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Awaitable, Callable, Iterable
from hashlib import sha256

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute

from . import metrics
from .config import load_settings

log = logging.getLogger("gateway.auth")

NAME = re.compile(r"[A-Za-z0-9._-]+")
DIGEST = re.compile(r"[0-9a-f]{64}")
ANONYMOUS = "anonymous"  # the caller when authentication is off
# Refused as configured names, because the audit ledger couldn't tell them apart: it uses "unknown"
# for rows from before it recorded callers.
RESERVED_NAMES = frozenset({ANONYMOUS, "unknown"})
HEADER = b"x-api-key"
MAX_KEY_BYTES = 1024  # generated keys have 43; don't hash whatever a stranger sends


def parse_api_keys(raw: str) -> dict[bytes, str]:
    """Parse API_KEYS into {digest: caller name}.

    Errors give only an entry's position: someone who mixes up the format may have put a
    usable key in either half.
    """
    names: dict[bytes, str] = {}
    for i, entry in enumerate(raw.split(","), start=1):
        name, _, digest = entry.strip().partition(":")
        if not NAME.fullmatch(name):
            raise ValueError(
                f"API_KEYS entry {i} must be name:sha256hex, with a name of letters, digits, '.', '_', '-'"
            )
        if name in RESERVED_NAMES:
            raise ValueError(f"API_KEYS entry {i} uses a reserved name ({', '.join(sorted(RESERVED_NAMES))})")
        if not DIGEST.fullmatch(digest):
            raise ValueError(f"API_KEYS entry {i} must end in a SHA-256 digest of 64 lowercase hex characters")
        if names.setdefault(bytes.fromhex(digest), name) != name:
            raise ValueError(f"API_KEYS entry {i} repeats an earlier entry's digest under another name")
    return names


class Authenticator:
    """Checks the X-API-Key header. Raises ValueError unless keys or anonymous access are configured."""

    def __init__(self, api_keys: str | None, allow_anonymous: bool):
        has_keys = bool(api_keys and api_keys.strip())
        if has_keys and allow_anonymous:
            raise ValueError("API_KEYS and ALLOW_ANONYMOUS=true can't be combined; unset one of them")
        if not has_keys and not allow_anonymous:
            raise ValueError(
                "API_KEYS is not set, so nobody could call the gateway. Create a key with"
                " `python -m gateway.apikey NAME`, or set ALLOW_ANONYMOUS=true for local development"
            )
        names = parse_api_keys(api_keys) if has_keys else {}
        # Resolving the metric labels here keeps them off the hot path and exports every series from the start.
        self._callers = {digest: (name, metrics.CALLER_REQUESTS.labels(name)) for digest, name in names.items()}
        self._missing = metrics.AUTH_FAILURES.labels("missing")
        self._invalid = metrics.AUTH_FAILURES.labels("invalid")
        self._anonymous = metrics.CALLER_REQUESTS.labels(ANONYMOUS) if allow_anonymous else None
        if allow_anonymous:
            log.warning("ALLOW_ANONYMOUS is on: anyone who can reach this gateway can use it")

    def check(self, headers: Iterable[tuple[bytes, bytes]]) -> str:
        """Count the caller and return its name, or raise a 401. Works on raw bytes, so no header can fail to decode."""
        if self._anonymous is not None:
            self._anonymous.inc()
            return ANONYMOUS
        values = [value.strip() for name, value in headers if name == HEADER]
        if not any(values):
            self._missing.inc()
            raise self._refusal()
        # A repeated header is refused: a proxy in front might have checked the other one.
        if len(values) == 1 and len(values[0]) <= MAX_KEY_BYTES:
            caller = self._callers.get(sha256(values[0]).digest())
            if caller is not None:
                name, requests = caller
                requests.inc()
                return name
        self._invalid.inc()
        raise self._refusal()

    @staticmethod
    def _refusal() -> HTTPException:
        return HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "ApiKey"})


class AuthenticatedRoute(APIRoute):
    """Checks the key, then the load, before FastAPI reads the body, which a dependency can't do."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def authenticated(request: Request) -> Response:
            request.state.caller = request.app.state.auth.check(request.scope["headers"])
            request.app.state.admission.check()
            return await handle(request)

        return authenticated


def main() -> None:
    """``python -m gateway.auth`` checks the settings. uvicorn with several workers exits 0 when they
    are bad, which looks like a clean stop, so the Docker image runs this first."""
    try:
        s = load_settings()
        Authenticator(s.api_keys, s.allow_anonymous)
    except ValueError as e:
        sys.exit(f"The gateway can't start: {e}")


if __name__ == "__main__":
    main()
