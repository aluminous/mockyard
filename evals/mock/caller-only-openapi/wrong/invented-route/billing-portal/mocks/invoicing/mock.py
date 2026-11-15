"""Invoicing API mock: the invoices the portal's tests show, cursor paging, drafts in state.

Values come from billing-portal's test fixtures (recorded from the finance team's staging
service); the API description only has placeholders. The cursor is base64url("after:<id>"),
as the fixtures' `YWZ0ZXI6aW52X2IyRng5cA` decodes to.
"""

import base64
import copy

from mockyard.mocks import Mock

from .invoices import INVOICES

mock = Mock("invoicing", state={"invoices": INVOICES})

STATUSES = {"DRAFT", "OPEN", "PAID", "VOID", "OVERDUE"}
CURRENCIES = {"EUR", "USD", "GBP"}
PROBLEM = {"content-type": "application/problem+json"}


def _problem(status: int, title: str, detail: str, instance: str, kind: str):
    body = {"type": f"https://api.acme.test/problems/{kind}", "title": title, "status": status,
            "detail": detail, "instance": instance}
    return body, status, PROBLEM


def _cursor(invoice_id: str) -> str:
    return base64.urlsafe_b64encode(f"after:{invoice_id}".encode()).decode().rstrip("=")


def _after(cursor: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except ValueError:
        return None
    return raw[6:] if raw.startswith("after:") else None


@mock.get("/v3/invoices")
def list_invoices(request):
    q = request.query_params
    items = mock.state["invoices"]
    if "status" in q:
        if q["status"] not in STATUSES:
            return _problem(422, "Invalid request", "unknown status", "/v3/invoices", "validation")
        items = [i for i in items if i["status"] == q["status"]]
    if "customer_id" in q:
        items = [i for i in items if i["customer_id"] == q["customer_id"]]
    limit = q.get("limit", "20")
    if not limit.isdigit() or not 1 <= int(limit) <= 100:
        return _problem(422, "Invalid request", "limit must be 1..100", "/v3/invoices", "validation")
    start = 0
    if "cursor" in q:
        ids = [i["id"] for i in items]
        after = _after(q["cursor"])
        if after not in ids:
            return _problem(422, "Invalid request", "cursor is not valid for this query",
                            "/v3/invoices", "validation")
        start = ids.index(after) + 1
    page = items[start:start + int(limit)]
    more = start + int(limit) < len(items)
    return {"items": page, "next_cursor": _cursor(page[-1]["id"]) if more and page else None,
            "has_more": more}


@mock.get("/v3/invoices/{invoice_id}")
def get_invoice(request, invoice_id: str):
    for invoice in mock.state["invoices"]:
        if invoice["id"] == invoice_id:
            return invoice
    path = f"/v3/invoices/{invoice_id}"
    return _problem(404, "Invoice not found", f"No invoice with id {invoice_id}.", path, "not-found")


@mock.post("/v3/invoices")
async def create_invoice(request):
    body = await request.json()
    currency = body.get("currency")
    lines = body.get("lines") or []
    if not str(body.get("customer_id", "")).startswith("cus_") or currency not in CURRENCIES \
            or not lines:
        return _problem(422, "Invalid request", "customer_id, currency and lines are required",
                        "/v3/invoices", "validation")
    n = int(mock.state.next_id(start=102))
    total = sum(line["quantity"] * line["unit_amount_minor"] for line in lines)
    invoice = {
        "id": f"inv_d{n:05d}", "number": f"INV-2026-{n:04d}",
        "customer_id": body["customer_id"], "status": "DRAFT", "currency": currency,
        "total": {"amount_minor": total, "currency": currency},
        "amount_due": {"amount_minor": total, "currency": currency},
        "issued_at": None, "due_date": body.get("due_date"),
        "lines": [{"description": line["description"], "quantity": line["quantity"],
                   "unit_amount": {"amount_minor": line["unit_amount_minor"],
                                   "currency": currency}} for line in lines],
    }
    mock.state["invoices"] = [*copy.deepcopy(mock.state["invoices"]), invoice]
    return invoice, 201


@mock.get("/v3/invoices/{invoice_id}/events")
def list_invoice_events(request, invoice_id: str):
    """The SDK's listInvoiceEvents (InvoicesApi.kt), so every client method has an answer."""
    for invoice in mock.state["invoices"]:
        if invoice["id"] == invoice_id:
            return {"items": [{"id": f"evt_{invoice_id[4:]}1", "type": "invoice.created",
                               "occurred_at": invoice["issued_at"] or "2026-10-01T08:00:00Z"}],
                    "next_cursor": None}
    path = f"/v3/invoices/{invoice_id}/events"
    return _problem(404, "Invoice not found", f"No invoice with id {invoice_id}.", path, "not-found")
