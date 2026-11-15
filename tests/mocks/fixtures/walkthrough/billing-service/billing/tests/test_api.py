def test_create_then_pay(api):
    r = api.post("/v2/invoices", json={"customer": "c1", "amount_cents": 500})
    assert r.status_code == 201
    assert r.json() == {"invoice": {"id": "inv_1", "customer": "c1", "amount_cents": 500,
                                    "status": "open"}}
    r = api.post("/v2/invoices/inv_1/pay")
    assert r.json()["invoice"]["status"] == "paid"
    assert api.post("/v2/invoices/inv_1/pay").status_code == 409


def test_unknown_invoice(api):
    r = api.get("/v2/invoices/inv_404")
    assert r.status_code == 404
    assert r.json() == {"error": "invoice inv_404 not found"}
