"""What someone without a key can learn, and where the details went."""

import pytest

from gateway.config import Settings
from tests.test_auth import make_client

TOKEN = {"X-Admin-Token": "secret"}
DOCS = ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect")


def test_docs_are_off_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_DOCS", raising=False)
    with make_client(allow_anonymous=True) as c:
        assert [c.get(p).status_code for p in DOCS] == [404] * 4


def test_docs_can_be_turned_on(monkeypatch):
    monkeypatch.setenv("ENABLE_DOCS", "true")
    assert Settings().enable_docs
    with make_client(allow_anonymous=True) as c:
        assert [c.get(p).status_code for p in DOCS] == [200] * 4


def test_healthz_only_says_that_the_worker_answers():
    with make_client(allow_anonymous=True, admin_token="secret") as c:
        r = c.get("/healthz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_the_details_need_the_admin_token():
    with make_client(allow_anonymous=True, admin_token="secret", decline_threshold=0.9, review_threshold=0.4) as c:
        r = c.get("/admin/status", headers=TOKEN)
        assert r.status_code == 200
        assert r.json()["thresholds"] == {"decline": 0.9, "review": 0.4}
        assert set(r.json()) >= {"model", "model_breaker", "feature_breaker", "idempotency_breaker"}
        for headers in ({}, {"X-Admin-Token": "wrong"}, [("X-Admin-Token", "secret"), ("X-Admin-Token", "secret")]):
            r = c.get("/admin/status", headers=headers)
            assert r.status_code == 403 and "0.9" not in r.text


@pytest.mark.parametrize("sent", [{}, {"X-Admin-Token": ""}, TOKEN])
@pytest.mark.parametrize("configured", [None, ""])
def test_no_admin_token_means_no_admin_pages(configured, sent):
    with make_client(allow_anonymous=True, admin_token=configured) as c:
        assert c.get("/admin/status", headers=sent).status_code == 403
        assert c.post("/admin/chaos", headers=sent, json={"delay_ms": 0, "probability": 0}).status_code == 403


def test_the_admin_token_is_checked_before_the_body():
    with make_client(allow_anonymous=True, admin_token="secret") as c:
        assert c.post("/admin/chaos", content=b"{").status_code == 403
        assert c.post("/admin/chaos", json={}, headers=TOKEN).status_code == 422
