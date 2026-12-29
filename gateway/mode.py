"""Watch-only mode: score and record every payment, block none.

The pipeline makes the same decision in both modes, and the ledger and the metrics keep it together
with the mode. Only the answer to the caller differs, and ``answer`` is the one place that changes it.
"""

from __future__ import annotations

import logging

from . import metrics
from .schemas import Decision, Mode

log = logging.getLogger("gateway")


def answer(response: dict, mode: str) -> dict:
    """What the caller is told, for a new decision and for a stored one alike.

    A retry can span a switch between modes. In watch mode it never blocks, even if the stored answer
    was a real DECLINE. In enforce mode it gets the APPROVE it was given in watch mode, because the
    caller may have acted on that already.
    """
    if mode != Mode.watch:
        return response
    return {
        **response,
        "decision": Decision.approve.value,
        "mode": Mode.watch.value,
        "would_decide": response.get("would_decide", response["decision"]),
    }


def announce(mode: str) -> None:
    for m in Mode:
        metrics.GATEWAY_MODE.labels(m.value).set(m == mode)
    if mode == Mode.watch:
        log.warning("GATEWAY_MODE=watch: every payment is answered APPROVE and nothing is blocked")
    else:
        log.info("GATEWAY_MODE=enforce: callers get the real decisions")
