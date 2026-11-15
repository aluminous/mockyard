"""Billing service HTTP handlers (the real dependency)."""

from billing.store import Invoice, conflict, not_found, router


@router.post("/v2/invoices", status=201)
def create_invoice(body: dict) -> dict:
    invoice = Invoice.create(customer=body["customer"], amount_cents=body["amount_cents"])
    return {"invoice": invoice.to_dict()}


@router.get("/v2/invoices/{invoice_id}")
def get_invoice(invoice_id: str) -> dict:
    invoice = Invoice.get(invoice_id) or not_found(f"invoice {invoice_id} not found")
    return {"invoice": invoice.to_dict()}


@router.post("/v2/invoices/{invoice_id}/pay")
def pay_invoice(invoice_id: str) -> dict:
    invoice = Invoice.get(invoice_id) or not_found(f"invoice {invoice_id} not found")
    if invoice.status == "paid":
        conflict("invoice already paid")
    invoice.status = "paid"
    return {"invoice": invoice.to_dict()}


@router.get("/v2/ready")
def ready() -> dict:
    return {"ready": True}
