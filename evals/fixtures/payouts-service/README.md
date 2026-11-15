# payouts-service

Sends payouts (bank transfers to a beneficiary) and quotes FX rates for treasury.

* `POST /v1/payouts`: create a payout. Requires an `Idempotency-Key` header: retrying with the
  same key and the same body returns the original payout; the same key with a different body is
  a 409.
* `GET /v1/payouts/{payout_id}`
* `GET /v1/fx/quote?sell=EUR&buy=USD`: rate limited per client token.
* `GET /healthz`

Every `/v1` route needs `Authorization: Bearer <token>`.

Run locally: `pip install -e '.[test]' && python -m payouts --port 8080`; tests: `pytest`.
