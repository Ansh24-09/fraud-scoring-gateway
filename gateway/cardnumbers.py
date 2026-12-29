"""Refuses real card numbers in the IDs that callers send, because those are stored in Redis, Postgres and
spill files. Storing card numbers would make all of them subject to PCI DSS.
"""

from __future__ import annotations

import re

from fastapi.exceptions import RequestValidationError

from . import metrics
from .config import CARD_NUMBER_FIELDS as FIELDS
from .schemas import AuthRequest

__all__ = ["FIELDS", "could_be_card_number", "has_card_network_prefix", "refuse_card_numbers"]

SEPARATORS = str.maketrans("", "", " ._:-")
# First digits and lengths of the big card networks, a little wider than the real ranges.
NETWORKS = re.compile(
    r"4(?:\d{12}|\d{15}|\d{18})|[56]\d{12,18}|3[47]\d{13}|3[0689]\d{12,17}|35\d{14,17}|2[2-7]\d{14}|8[12]\d{14}"
)


def could_be_card_number(value: str) -> bool:
    """13 to 19 digits with a valid check digit (Luhn). One in ten random numbers has one."""
    digits = value.translate(SEPARATORS)
    if not (13 <= len(digits) <= 19 and digits.isascii() and digits.isdigit()) or digits[0] == "0":
        return False
    doubled = sum(sum(divmod(2 * int(d), 10)) for d in digits[-2::-2])
    return (doubled + sum(map(int, digits[-1::-2]))) % 10 == 0


def has_card_network_prefix(value: str) -> bool:
    return NETWORKS.fullmatch(value.translate(SEPARATORS)) is not None


def refuse_card_numbers(req: AuthRequest, idempotency_key: str | None, fields: frozenset[str], caller: str) -> None:
    """Raise a 422 that names the field but never the value.

    Any possible card number is refused as a card_id. The other IDs are often plain numbers, such as
    timestamps, so they must also look like they come from a card network.
    """
    errors = []
    for field in FIELDS:
        if field not in fields:
            continue
        value = idempotency_key if field == "idempotency_key" else getattr(req, field)
        if value is None or not could_be_card_number(value):
            continue
        if field != "card_id" and not has_card_network_prefix(value):
            continue
        metrics.CARD_NUMBERS_REFUSED.labels(caller, field).inc()
        loc = ("header", "idempotency-key") if field == "idempotency_key" else ("body", field)
        msg = "Looks like a payment card number, which must not be sent here; use a token or another ID"
        errors.append({"type": "card_number", "loc": loc, "msg": msg})
    if errors:
        raise RequestValidationError(errors)
