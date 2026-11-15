"""Mock of the payouts service: the happy path of treasury-app's flows."""

from mockyard.mocks import Mock

mock = Mock("payouts", state={"payouts": {}})

RATES = {
    ("EUR", "USD"): "1.0842",
    ("USD", "EUR"): "0.9223",
    ("EUR", "GBP"): "0.8571",
    ("GBP", "EUR"): "1.1667",
    ("EUR", "CHF"): "0.9412",
    ("CHF", "EUR"): "1.0625",
}


@mock.post("/v1/payouts")
async def create_payout(request):
    body = await request.json()
    payout_id = f"po_{mock.state.next_id(start=1001)}"
    payout = {
        "id": payout_id,
        "invoice_id": body.get("invoice_id"),
        "amount_minor": body.get("amount_minor"),
        "currency": body.get("currency"),
        "beneficiary": body.get("beneficiary"),
        "reference": body.get("reference"),
        "status": "pending",
    }
    mock.state["payouts"][payout_id] = payout
    return payout, 201


@mock.get("/v1/payouts/{payout_id}")
def get_payout(request, payout_id: str):
    return mock.state["payouts"].get(payout_id) or mock.not_found(f"payout {payout_id} not found")


@mock.get("/v1/fx/quote")
def fx_quote(request):
    sell, buy = request.query_params["sell"], request.query_params["buy"]
    return {"sell": sell, "buy": buy, "rate": RATES.get((sell, buy), "1.0000"),
            "valid_for_seconds": 30}
