"""Idempotency keys for POST /v1/payouts.

A key remembers the request body it was first used with and the payout it created. The same key
with the same body returns that payout again (a safe retry after a timeout); the same key with a
different body is a client bug and answers 409."""

from fastapi import HTTPException, status

from payouts.models import Payout, PayoutRequest


class IdempotencyStore:
    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], tuple[PayoutRequest, Payout]] = {}

    def lookup(self, token: str, key: str, body: PayoutRequest) -> Payout | None:
        hit = self._seen.get((token, key))
        if hit is None:
            return None
        first_body, payout = hit
        if first_body != body:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "idempotency_key_reused",
                    "message": f"Idempotency-Key {key} was already used with a different "
                    "request body",
                },
            )
        return payout

    def remember(self, token: str, key: str, body: PayoutRequest, payout: Payout) -> None:
        self._seen[(token, key)] = (body, payout)
