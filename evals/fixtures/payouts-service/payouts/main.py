"""HTTP API of the payouts service."""

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status

from payouts.auth import client_token
from payouts.idempotency import IdempotencyStore
from payouts.models import Currency, Payout, PayoutRequest, Quote
from payouts.ratelimit import RateLimiter

# Indicative mid rates, refreshed by a job in production; fixed here.
RATES = {
    ("EUR", "USD"): "1.0842",
    ("USD", "EUR"): "0.9223",
    ("EUR", "GBP"): "0.8571",
    ("GBP", "EUR"): "1.1667",
    ("EUR", "CHF"): "0.9412",
    ("CHF", "EUR"): "1.0625",
}

app = FastAPI(title="payouts", version="4.2.0")
app.state.payouts = {}
app.state.next_id = 1001
app.state.idempotency = IdempotencyStore()
app.state.quotes = RateLimiter()


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "version": app.version}


@app.post("/v1/payouts", status_code=status.HTTP_201_CREATED, response_model=Payout)
def create_payout(
    body: PayoutRequest,
    token: str = Depends(client_token),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=64),
) -> Payout:
    store: IdempotencyStore = app.state.idempotency
    previous = store.lookup(token, idempotency_key, body)
    if previous is not None:
        return previous
    payout_id = f"po_{app.state.next_id}"
    app.state.next_id += 1
    payout = Payout(id=payout_id, status="pending", **body.model_dump())
    app.state.payouts[payout_id] = payout
    store.remember(token, idempotency_key, body, payout)
    return payout


@app.get("/v1/payouts/{payout_id}", response_model=Payout)
def get_payout(payout_id: str, token: str = Depends(client_token)) -> Payout:
    payout = app.state.payouts.get(payout_id)
    if payout is None:
        raise HTTPException(status_code=404, detail=f"payout {payout_id} not found")
    return payout


@app.get("/v1/fx/quote", response_model=Quote)
def fx_quote(
    sell: Currency = Query(), buy: Currency = Query(), token: str = Depends(client_token)
) -> Quote:
    app.state.quotes.hit(token)
    rate = RATES.get((sell, buy))
    if rate is None:
        raise HTTPException(status_code=404, detail=f"no rate for {sell}/{buy}")
    return Quote(sell=sell, buy=buy, rate=rate, valid_for_seconds=30)
