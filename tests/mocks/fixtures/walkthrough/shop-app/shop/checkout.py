from shop import billing_client


def checkout(customer: str, amount_cents: int) -> str:
    if not billing_client.billing_ready():
        raise RuntimeError("billing is not ready")
    invoice = billing_client.create_invoice(customer, amount_cents)
    billing_client.pay_invoice(invoice["id"])
    return billing_client.get_invoice(invoice["id"])["status"]
