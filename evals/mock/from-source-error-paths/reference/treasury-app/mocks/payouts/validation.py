"""FastAPI/pydantic v2 validation errors for PayoutRequest (payouts/models.py), in the shape
FastAPI answers 422 with: {"detail": [{type, loc, msg, input, ctx?}, ...]}."""

import re

CURRENCIES = ("EUR", "USD", "GBP", "CHF")
IBAN = r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$"
_MISSING = object()


def _err(type_, loc, msg, input_, ctx=None):
    e = {"type": type_, "loc": loc, "msg": msg, "input": input_}
    if ctx is not None:
        e["ctx"] = ctx
    return e


def _string(errors, loc, value, *, min_length=None, max_length=None, pattern=None):
    if value is _MISSING:
        errors.append(_err("missing", loc, "Field required", None))
    elif not isinstance(value, str):
        errors.append(_err("string_type", loc, "Input should be a valid string", value))
    elif min_length is not None and len(value) < min_length:
        errors.append(_err("string_too_short", loc,
                           f"String should have at least {min_length} character", value,
                           {"min_length": min_length}))
    elif max_length is not None and len(value) > max_length:
        errors.append(_err("string_too_long", loc,
                           f"String should have at most {max_length} characters", value,
                           {"max_length": max_length}))
    elif pattern is not None and not re.match(pattern, value):
        errors.append(_err("string_pattern_mismatch", loc,
                           f"String should match pattern '{pattern}'", value, {"pattern": pattern}))


def validate_payout(body, idempotency_key):
    """FastAPI validates the body and the header together; body errors come first."""
    errors = []
    if not isinstance(body, dict):
        errors.append(_err("model_attributes_type", ["body"],
                           "Input should be a valid dictionary or object to extract fields from",
                           body))
    else:
        _string(errors, ["body", "invoice_id"], body.get("invoice_id", _MISSING), min_length=1)
        amount = body.get("amount_minor", _MISSING)
        if amount is _MISSING:
            errors.append(_err("missing", ["body", "amount_minor"], "Field required", body))
        elif isinstance(amount, bool) or not isinstance(amount, int):
            errors.append(_err("int_type", ["body", "amount_minor"],
                               "Input should be a valid integer", amount))
        elif amount <= 0:
            errors.append(_err("greater_than", ["body", "amount_minor"],
                               "Input should be greater than 0", amount, {"gt": 0}))
        currency = body.get("currency", _MISSING)
        if currency is _MISSING:
            errors.append(_err("missing", ["body", "currency"], "Field required", body))
        elif currency not in CURRENCIES:
            expected = "'EUR', 'USD', 'GBP' or 'CHF'"
            errors.append(_err("literal_error", ["body", "currency"],
                               f"Input should be {expected}", currency, {"expected": expected}))
        beneficiary = body.get("beneficiary", _MISSING)
        if beneficiary is _MISSING:
            errors.append(_err("missing", ["body", "beneficiary"], "Field required", body))
        elif not isinstance(beneficiary, dict):
            errors.append(_err("model_type", ["body", "beneficiary"],
                               "Input should be a valid dictionary or instance of Beneficiary",
                               beneficiary))
        else:
            _string(errors, ["body", "beneficiary", "name"], beneficiary.get("name", _MISSING),
                    min_length=1, max_length=140)
            _string(errors, ["body", "beneficiary", "iban"], beneficiary.get("iban", _MISSING),
                    pattern=IBAN)
        reference = body.get("reference")
        if reference is not None:
            _string(errors, ["body", "reference"], reference, max_length=35)
        # pydantic reports a missing field's input as the whole object
        for e in errors:
            if e["type"] == "missing" and e["loc"][0] == "body" and e["input"] is None:
                parent = body
                for part in e["loc"][1:-1]:
                    parent = parent.get(part, {})
                e["input"] = parent
    if idempotency_key is None:
        errors.append(_err("missing", ["header", "Idempotency-Key"], "Field required", None))
    elif not 8 <= len(idempotency_key) <= 64:
        errors.append(_err("string_too_short" if len(idempotency_key) < 8 else "string_too_long",
                           ["header", "Idempotency-Key"], "invalid length", idempotency_key))
    return errors
