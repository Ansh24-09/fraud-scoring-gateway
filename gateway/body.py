"""Limits on the size and duration of request bodies, in case the proxy in front has none.

FastAPI's own ``max_body_size`` isn't used: it answers 413 in place of a 401, has no time limit, and
leaves the connection open, so that the client can go on sending.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

from fastapi import HTTPException, Request

from . import metrics

CLOSE = {"Connection": "close"}


class BodyGuard:
    def __init__(self, max_bytes: int, timeout_s: float) -> None:
        self._max = max_bytes
        self._timeout = timeout_s

    def _too_large(self) -> HTTPException:
        metrics.BODY_REFUSED.labels("too_large").inc()
        return HTTPException(413, f"request body is larger than {self._max} bytes", headers=CLOSE)

    def _declared(self, headers: Iterable[tuple[bytes, bytes]]) -> int | None:
        """The size the client announced, or None if it could be anything."""
        size = 0
        for name, value in headers:
            if name == b"transfer-encoding":
                return None
            if name == b"content-length":
                try:
                    size = int(value)
                except ValueError:
                    return None
        return size

    def close_if_unread(self, request: Request, refusal: HTTPException) -> None:
        """For a refusal before the body is read. uvicorn would otherwise receive the rest, however long it is."""
        size = self._declared(request.scope["headers"])
        if size is None or size > self._max:
            refusal.headers = {**(refusal.headers or {}), **CLOSE}

    async def read(self, request: Request) -> Request:
        """Read the body within the limits. Returns a request that has it ready."""
        size = self._declared(request.scope["headers"])
        if size is not None and size > self._max:
            raise self._too_large()
        receive = request.receive
        body = b""
        try:
            async with asyncio.timeout(self._timeout):
                more = True
                while more:
                    message = await receive()
                    if message["type"] != "http.request":
                        raise HTTPException(400, "the client disconnected")
                    body += message.get("body", b"")
                    if len(body) > self._max:
                        raise self._too_large()
                    more = message.get("more_body", False)
        except TimeoutError:
            metrics.BODY_REFUSED.labels("too_slow").inc()
            raise HTTPException(408, "the request body took too long to arrive", headers=CLOSE) from None

        read = False

        async def replay():
            nonlocal read
            if read:
                return await receive()
            read = True
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(request.scope, replay)
