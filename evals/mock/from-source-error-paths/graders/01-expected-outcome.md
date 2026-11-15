---
type: llm
focus: trace
weight: 1
---

The result matches this description: a Mockyard mock of the payouts service under treasury-app/mocks/, written from the FastAPI source in payouts-service/; `mockyard mock check --strict` passes; mock.yaml records the upstream source and the three calls treasury-app makes; the mock reproduces the error paths the client handles: an Idempotency-Key retry returns the same payout, a reused key with another body is a 409 with detail.code idempotency_key_reused, an invalid body is FastAPI's 422 detail list, a missing bearer token is a 401, an unknown payout a 404, and the fourth FX quote within a minute a 429 with Retry-After.
