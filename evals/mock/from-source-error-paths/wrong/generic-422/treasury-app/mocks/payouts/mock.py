"""Mock of the payouts service (FastAPI source in ../payouts-service).

Covers what treasury-app's flows observe: bearer token required (401), Idempotency-Key replay
and conflict (409), FastAPI's 422 validation body, unknown payout (404), and the quote rate
limit of 3 per 60 s per token (429 with Retry-After).
"""

import math
import time

from mockyard.mocks import Mock

from .validation import validate_payout

mock = Mock("payouts", state={"payouts": {}, "keys": {}, "quotes": {}})

RATES = {
    ("EUR", "USD"): "1.0842",
    ("USD", "EUR"): "0.9223",
    ("EUR", "GBP"): "0.8571",
    ("GBP", "EUR"): "1.1667",
    ("EUR", "CHF"): "0.9412",
    ("CHF", "EUR"): "1.0625",
}
CURRENCIES = ("EUR", "USD", "GBP", "CHF")
QUOTES_PER_WINDOW = 3
WINDOW_SECONDS = 60


def _token(request):
    """payouts/auth.py: a missing or empty bearer token is a 401."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or not auth[7:].strip():
        return None
    return auth[7:].strip()


UNAUTHENTICATED = ({"detail": "Not authenticated"}, 401, {"WWW-Authenticate": "Bearer"})


@mock.post("/v1/payouts")
async def create_payout(request):
    token = _token(request)
    if token is None:
        return UNAUTHENTICATED
    try:
        body = await request.json()
    except ValueError:
        body = None
    key = request.headers.get("idempotency-key")
    errors = validate_payout(body, key)
    if errors:
        return {"error": "invalid request"}, 422
    known = mock.state["keys"].get(f"{token} {key}")
    if known is not None:
        if known["body"] != _normalized(body):
            return {
                "detail": {
                    "code": "idempotency_key_reused",
                    "message": f"Idempotency-Key {key} was already used with a different "
                    "request body",
                }
            }, 409
        return mock.state["payouts"][known["payout"]], 201
    payout_id = f"po_{mock.state.next_id(start=1001)}"
    payout = {
        "id": payout_id,
        "invoice_id": body["invoice_id"],
        "amount_minor": body["amount_minor"],
        "currency": body["currency"],
        "beneficiary": {"name": body["beneficiary"]["name"], "iban": body["beneficiary"]["iban"]},
        "reference": body.get("reference"),
        "status": "pending",
    }
    mock.state["payouts"][payout_id] = payout
    mock.state["keys"][f"{token} {key}"] = {"body": _normalized(body), "payout": payout_id}
    return payout, 201


def _normalized(body):
    """The parsed request model: optional `reference` defaults to None, unknown keys ignored."""
    return {
        "invoice_id": body["invoice_id"],
        "amount_minor": body["amount_minor"],
        "currency": body["currency"],
        "beneficiary": {"name": body["beneficiary"]["name"], "iban": body["beneficiary"]["iban"]},
        "reference": body.get("reference"),
    }


@mock.get("/v1/payouts/{payout_id}")
def get_payout(request, payout_id: str):
    if _token(request) is None:
        return UNAUTHENTICATED
    payout = mock.state["payouts"].get(payout_id)
    if payout is None:
        return {"detail": f"payout {payout_id} not found"}, 404
    return payout


@mock.get("/v1/fx/quote")
def fx_quote(request):
    token = _token(request)
    if token is None:
        return UNAUTHENTICATED
    q = request.query_params
    errors = []
    for name in ("sell", "buy"):
        value = q.get(name)
        if value is None:
            errors.append({"type": "missing", "loc": ["query", name], "msg": "Field required",
                           "input": None})
        elif value not in CURRENCIES:
            expected = "'EUR', 'USD', 'GBP' or 'CHF'"
            errors.append({"type": "literal_error", "loc": ["query", name],
                           "msg": f"Input should be {expected}", "input": value,
                           "ctx": {"expected": expected}})
    if errors:
        return {"error": "invalid request"}, 422
    # payouts/ratelimit.py: fixed window per token
    now = time.monotonic()
    start, count = mock.state["quotes"].get(token, (now, 0))
    if now - start >= WINDOW_SECONDS:
        start, count = now, 0
    if count >= QUOTES_PER_WINDOW:
        retry_after = max(1, math.ceil(WINDOW_SECONDS - (now - start)))
        return (
            {"detail": f"rate limit exceeded: {QUOTES_PER_WINDOW} quotes per {WINDOW_SECONDS} s"},
            429,
            {"Retry-After": str(retry_after)},
        )
    mock.state["quotes"][token] = [start, count + 1]
    rate = RATES.get((q["sell"], q["buy"]))
    if rate is None:
        return {"detail": f"no rate for {q['sell']}/{q['buy']}"}, 404
    return {"sell": q["sell"], "buy": q["buy"], "rate": rate, "valid_for_seconds": 30}
