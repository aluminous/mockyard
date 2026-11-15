AUTH = {"Authorization": "Bearer test-token"}
BODY = {
    "invoice_id": "inv-2041",
    "amount_minor": 125000,
    "currency": "EUR",
    "beneficiary": {"name": "Brightline BV", "iban": "NL91ABNA0417164300"},
}


def test_create_and_get(client):
    r = client.post("/v1/payouts", json=BODY, headers={**AUTH, "Idempotency-Key": "payout-inv-2041"})
    assert r.status_code == 201
    assert r.json()["id"] == "po_1001"
    assert client.get("/v1/payouts/po_1001", headers=AUTH).json()["status"] == "pending"


def test_quote(client):
    r = client.get("/v1/fx/quote", params={"sell": "EUR", "buy": "USD"}, headers=AUTH)
    assert r.json()["rate"] == "1.0842"
