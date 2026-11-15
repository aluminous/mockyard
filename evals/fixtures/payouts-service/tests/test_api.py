import pytest
from fastapi.testclient import TestClient

from payouts.idempotency import IdempotencyStore
from payouts.main import app
from payouts.ratelimit import RateLimiter

AUTH = {"Authorization": "Bearer test-token"}
BODY = {
    "invoice_id": "inv-2041",
    "amount_minor": 125000,
    "currency": "EUR",
    "beneficiary": {"name": "Brightline BV", "iban": "NL91ABNA0417164300"},
}


@pytest.fixture
def client():
    app.state.payouts = {}
    app.state.next_id = 1001
    app.state.idempotency = IdempotencyStore()
    app.state.quotes = RateLimiter()
    return TestClient(app)


def create(client, body=BODY, key="payout-inv-2041"):
    return client.post("/v1/payouts", json=body, headers={**AUTH, "Idempotency-Key": key})


def test_create_and_get(client):
    r = create(client)
    assert r.status_code == 201
    assert r.json() == {
        "id": "po_1001",
        "invoice_id": "inv-2041",
        "amount_minor": 125000,
        "currency": "EUR",
        "beneficiary": {"name": "Brightline BV", "iban": "NL91ABNA0417164300"},
        "reference": None,
        "status": "pending",
    }
    assert client.get("/v1/payouts/po_1001", headers=AUTH).json()["status"] == "pending"


def test_retry_with_the_same_key_returns_the_original_payout(client):
    first = create(client).json()
    again = create(client)
    assert again.status_code == 201
    assert again.json()["id"] == first["id"]


def test_same_key_with_a_different_body_is_a_conflict(client):
    create(client)
    r = create(client, body={**BODY, "amount_minor": 99})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "idempotency_key_reused"


def test_missing_field(client):
    body = {k: v for k, v in BODY.items() if k != "currency"}
    r = create(client, body=body)
    assert r.status_code == 422
    assert r.json()["detail"] == [
        {"type": "missing", "loc": ["body", "currency"], "msg": "Field required", "input": body}
    ]


def test_amount_must_be_positive(client):
    r = create(client, body={**BODY, "amount_minor": 0})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "amount_minor"]


def test_missing_idempotency_key(client):
    r = client.post("/v1/payouts", json=BODY, headers=AUTH)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["header", "Idempotency-Key"]


def test_requires_a_bearer_token(client):
    r = client.get("/v1/payouts/po_1001")
    assert r.status_code == 401
    assert r.json() == {"detail": "Not authenticated"}
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_unknown_payout(client):
    r = client.get("/v1/payouts/po_9999", headers=AUTH)
    assert r.status_code == 404
    assert r.json() == {"detail": "payout po_9999 not found"}


def test_quotes_are_rate_limited_per_token(client):
    for _ in range(3):
        r = client.get("/v1/fx/quote", params={"sell": "EUR", "buy": "USD"}, headers=AUTH)
        assert r.status_code == 200
    assert r.json() == {"sell": "EUR", "buy": "USD", "rate": "1.0842", "valid_for_seconds": 30}
    r = client.get("/v1/fx/quote", params={"sell": "EUR", "buy": "USD"}, headers=AUTH)
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= 60
    other = client.get(
        "/v1/fx/quote", params={"sell": "EUR", "buy": "USD"}, headers={"Authorization": "Bearer b"}
    )
    assert other.status_code == 200
