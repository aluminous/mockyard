"""Bearer authentication. Tokens are validated by the API gateway in front of this service; here
we only require that one is present, and use it to identify the client (rate limits,
idempotency keys)."""

from fastapi import Header, HTTPException, status


def client_token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer ") or not authorization[7:].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return authorization[7:].strip()
