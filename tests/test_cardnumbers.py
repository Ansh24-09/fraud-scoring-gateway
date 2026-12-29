"""Real card numbers must never get into Redis, Postgres, spill files or logs."""

import logging

import pytest
import redis
from prometheus_client import REGISTRY

from gateway.cardnumbers import FIELDS, could_be_card_number, has_card_network_prefix
from gateway.config import Settings
from tests.test_api import txn
from tests.test_reliability import make_client, post

# Test numbers with the prefixes of the card networks, 13 to 19 digits.
CARDS = [
    "4222222222222",
    "30569309025904",
    "378282246310005",
    "4111111111111111",
    "5555555555554444",
    "2223003122003222",
    "6011111111111117",
    "3530111333300000",
    "6200000000000000000",
]
VISA = "4111111111111111"


@pytest.mark.parametrize("card", CARDS)
@pytest.mark.parametrize("sep", ["", "-", ".", "_", ":", " "])
def test_card_numbers_are_recognised(card, sep):
    value = sep.join(card[i : i + 4] for i in range(0, len(card), 4))
    assert could_be_card_number(value) and has_card_network_prefix(value)


@pytest.mark.parametrize(
    "token",
    [
        "c000042",
        "tok_1NXWPnCo6bFb1KQto6C8OWvE",
        "4111111111111112",  # wrong check digit
        "0000000000000000",  # no card starts with 0
        "411111111111",  # 12 digits
        "41111111111111111111",  # 20 digits
        "card-4111",
        "550e8400-e29b-41d4-a716-446655440000",
        "٤١١١١١١١١١١١١١١١",  # digits, but not ASCII
        "",
    ],
)
def test_tokens_are_not(token):
    assert not could_be_card_number(token)


def luhn_valid(prefix):
    return next(v for d in range(10) if could_be_card_number(v := f"{prefix}{d}"))


@pytest.mark.parametrize("prefix", ["176730000000", "176730000000000", "134567890123456789", "98765432109876"])
def test_numeric_ids_that_pass_the_luhn_check_by_chance(prefix):
    """Timestamps and sequence numbers are normal transaction IDs, and one in ten has a valid check digit."""
    assert not has_card_network_prefix(luhn_valid(prefix))


def sent(field, value):
    if field == "idempotency_key":
        return txn("t"), {"Idempotency-Key": value}
    return {**txn("t"), field: value}, {}


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("card", [VISA, "4111-1111-1111-1111"])
def test_a_card_number_is_refused_and_appears_nowhere(redis_url, field, card, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    body, headers = sent(field, card)
    labels = {"caller": "anonymous", "field": field}
    with make_client(redis_url) as c:
        before = REGISTRY.get_sample_value("fraud_card_numbers_refused_total", labels) or 0
        r = post(c, body, **headers)
        assert r.status_code == 422
        (error,) = r.json()["detail"]
        loc = ["header", "idempotency-key"] if field == "idempotency_key" else ["body", field]
        assert error["type"] == "card_number" and error["loc"] == loc
        assert not list(redis.Redis.from_url(redis_url).scan_iter())
        assert not c.app.state.pipeline.ledger.rows
        assert REGISTRY.get_sample_value("fraud_card_numbers_refused_total", labels) == before + 1
        assert post(c, txn("t")).status_code == 200  # the txn_id wasn't used up
        out = "".join((r.text, c.get("/metrics").text, caplog.text, *capfd.readouterr()))
    assert card not in out and card[:9] not in out


@pytest.mark.parametrize("value", ["4111 1111 1111 1111", 4111111111111111, ["4111111111111111"]])
def test_other_validation_errors_do_not_echo_it_either(redis_url, value, caplog):
    caplog.set_level(logging.DEBUG)
    with make_client(redis_url) as c:
        r = post(c, txn(card_id=value))
        assert r.status_code == 422 and "4111" not in r.text + caplog.text


def test_card_id_is_checked_more_strictly_than_the_other_ids(redis_url):
    number = luhn_valid("176730000000")
    with make_client(redis_url) as c:
        assert post(c, txn(number, merchant_id=number), **{"Idempotency-Key": number}).status_code == 200
        assert post(c, txn("t", card_id=number)).status_code == 422


def test_the_checked_fields_can_be_changed(redis_url):
    with make_client(redis_url, card_number_fields=frozenset({"txn_id", "merchant_id"})) as c:
        r = post(c, txn(VISA, merchant_id=VISA))
        assert r.status_code == 422
        assert [e["loc"][1] for e in r.json()["detail"]] == ["txn_id", "merchant_id"]
        assert post(c, txn(card_id=VISA)).status_code == 200


def test_settings(monkeypatch):
    monkeypatch.delenv("CARD_NUMBER_FIELDS", raising=False)
    assert Settings().card_number_fields == set(FIELDS)
    for raw, fields in {"": set(FIELDS), "off": set(), "card_id, txn_id": {"card_id", "txn_id"}}.items():
        monkeypatch.setenv("CARD_NUMBER_FIELDS", raw)
        assert Settings().card_number_fields == fields
    for raw in ("card", ","):
        monkeypatch.setenv("CARD_NUMBER_FIELDS", raw)
        with pytest.raises(ValueError, match="CARD_NUMBER_FIELDS"):
            Settings()
