// Errors the payouts HTTP wrapper raises for the service's error responses.

export class PayoutsError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = this.constructor.name;
    this.status = status;
    this.body = body;
  }
}

/** 401: no or expired token. */
export class AuthError extends PayoutsError {}

/** 404: unknown payout (or no FX rate for the pair). */
export class NotFoundError extends PayoutsError {}

/** 409 with detail.code: the Idempotency-Key was used before with a different request. */
export class IdempotencyConflictError extends PayoutsError {
  constructor(message, status, body) {
    super(message, status, body);
    this.code = body?.detail?.code;
  }
}

/** 422: FastAPI validation errors; `fields` maps "amount_minor" -> "Input should be ...". */
export class ValidationError extends PayoutsError {
  constructor(message, status, body) {
    super(message, status, body);
    this.fields = {};
    for (const err of Array.isArray(body?.detail) ? body.detail : []) {
      // loc is ["body", "beneficiary", "iban"], ["query", "buy"] or ["header", "Idempotency-Key"]
      const field = (err.loc || []).slice(1).join('.');
      this.fields[field] = err.msg;
    }
  }
}

/** 429 after the retries ran out. */
export class RateLimitedError extends PayoutsError {
  constructor(message, status, body, retryAfterSeconds) {
    super(message, status, body);
    this.retryAfterSeconds = retryAfterSeconds;
  }
}
