"""Client for the internal billing service."""

import os

import httpx


def _client() -> httpx.Client:
    return httpx.Client(base_url=os.environ.get("BILLING_URL", "http://billing.internal"))


def create_invoice(customer: str, amount_cents: int) -> dict:
    with _client() as c:
        r = c.post("/v2/invoices", json={"customer": customer, "amount_cents": amount_cents})
        r.raise_for_status()
        return r.json()["invoice"]


def pay_invoice(invoice_id: str) -> dict:
    with _client() as c:
        r = c.post(f"/v2/invoices/{invoice_id}/pay")
        r.raise_for_status()
        return r.json()["invoice"]


def get_invoice(invoice_id: str) -> dict:
    with _client() as c:
        r = c.get(f"/v2/invoices/{invoice_id}")
        r.raise_for_status()
        return r.json()["invoice"]


def billing_ready() -> bool:
    with _client() as c:
        return c.request("GET", "/v2/ready").status_code == 200
