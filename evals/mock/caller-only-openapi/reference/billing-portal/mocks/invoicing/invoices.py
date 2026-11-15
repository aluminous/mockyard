"""The invoices the portal's tests show (src/test/resources/fixtures/*.json), in list order."""


def _money(amount: int, currency: str) -> dict:
    return {"amount_minor": amount, "currency": currency}


def _line(description: str, quantity: int, unit: int, currency: str) -> dict:
    return {"description": description, "quantity": quantity, "unit_amount": _money(unit, currency)}


INVOICES = [
    {
        "id": "inv_7Hq2Lm", "number": "INV-2026-0091", "customer_id": "cus_N4kT8a",
        "status": "OPEN", "currency": "EUR",
        "total": _money(267000, "EUR"), "amount_due": _money(267000, "EUR"),
        "issued_at": "2026-10-01T08:00:00Z", "due_date": "2026-10-31",
        "lines": [_line("Platform subscription (October)", 1, 249000, "EUR"),
                  _line("Additional seats", 12, 1500, "EUR")],
    },
    {
        "id": "inv_b2Fx9p", "number": "INV-2026-0094", "customer_id": "cus_Qa71Zr",
        "status": "OPEN", "currency": "EUR",
        "total": _money(360000, "EUR"), "amount_due": _money(360000, "EUR"),
        "issued_at": "2026-10-03T09:30:00Z", "due_date": "2026-11-02",
        "lines": [_line("Implementation workshop", 2, 180000, "EUR")],
    },
    {
        "id": "inv_Rk4sWz", "number": "INV-2026-0097", "customer_id": "cus_N4kT8a",
        "status": "OPEN", "currency": "EUR",
        "total": _money(85800, "EUR"), "amount_due": _money(65800, "EUR"),
        "issued_at": "2026-10-06T07:15:00Z", "due_date": "2026-11-05",
        "lines": [_line("Usage overage (September)", 3400, 12, "EUR"),
                  _line("Priority support", 1, 45000, "EUR")],
    },
    {
        "id": "inv_Ue8yJd", "number": "INV-2026-0099", "customer_id": "cus_Hm3Vq0",
        "status": "OPEN", "currency": "USD",
        "total": _money(199000, "USD"), "amount_due": _money(199000, "USD"),
        "issued_at": "2026-10-07T13:00:00Z", "due_date": "2026-11-06",
        "lines": [_line("Platform subscription (October)", 1, 199000, "USD")],
    },
]
