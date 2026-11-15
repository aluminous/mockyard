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
