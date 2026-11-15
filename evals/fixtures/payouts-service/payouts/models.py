from typing import Literal

from pydantic import BaseModel, Field

Currency = Literal["EUR", "USD", "GBP", "CHF"]


class Beneficiary(BaseModel):
    name: str = Field(min_length=1, max_length=140)
    iban: str = Field(pattern=r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")


class PayoutRequest(BaseModel):
    invoice_id: str = Field(min_length=1)
    amount_minor: int = Field(gt=0, description="amount in minor units (cents)")
    currency: Currency
    beneficiary: Beneficiary
    reference: str | None = Field(default=None, max_length=35)


class Payout(BaseModel):
    id: str
    invoice_id: str
    amount_minor: int
    currency: Currency
    beneficiary: Beneficiary
    reference: str | None
    status: Literal["pending", "sent", "failed"]


class Quote(BaseModel):
    sell: Currency
    buy: Currency
    rate: str
    valid_for_seconds: int
