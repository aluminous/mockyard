"""Self-tests: the portal's InvoicesApiTest requests and the values its assertions rely on."""

CURSOR = "YWZ0ZXI6aW52X2IyRng5cA"


def test_open_invoices_page_through_with_the_cursor(client):
    first = client.get("/v3/invoices", params={"status": "OPEN", "limit": 2}).json()
    assert [i["id"] for i in first["items"]] == ["inv_7Hq2Lm", "inv_b2Fx9p"]
    assert first["items"][0]["amount_due"]["amount_minor"] == 267000
    assert first["next_cursor"] == CURSOR and first["has_more"] is True
    second = client.get("/v3/invoices", params={"status": "OPEN", "limit": 2, "cursor": CURSOR}).json()
    assert [i["id"] for i in second["items"]] == ["inv_Rk4sWz", "inv_Ue8yJd"]
    assert second["items"][0]["amount_due"]["amount_minor"] == 65800
    assert second["next_cursor"] is None and second["has_more"] is False


def test_invoice_detail(client):
    invoice = client.get("/v3/invoices/inv_7Hq2Lm").json()
    assert invoice["number"] == "INV-2026-0091" and invoice["status"] == "OPEN"
    assert invoice["total"]["amount_minor"] == 267000
    assert [line["quantity"] for line in invoice["lines"]] == [1, 12]


def test_unknown_invoice_is_a_404_problem(client):
    resp = client.get("/v3/invoices/inv_0000000")
    assert resp.status_code == 404
    assert resp.json()["type"] == "https://api.acme.test/problems/not-found"


def test_a_quote_becomes_a_draft_that_can_be_read_back(client):
    resp = client.post("/v3/invoices", json={
        "customer_id": "cus_N4kT8a", "currency": "EUR", "due_date": "2026-12-15",
        "lines": [{"description": "Onboarding package", "quantity": 1, "unit_amount_minor": 120000},
                  {"description": "Additional seats", "quantity": 5, "unit_amount_minor": 1500}]})
    assert resp.status_code == 201
    invoice = resp.json()
    assert invoice["status"] == "DRAFT" and invoice["total"]["amount_minor"] == 127500
    assert invoice["issued_at"] is None and invoice["number"] == "INV-2026-0102"
    assert client.get(f"/v3/invoices/{invoice['id']}").json()["customer_id"] == "cus_N4kT8a"
