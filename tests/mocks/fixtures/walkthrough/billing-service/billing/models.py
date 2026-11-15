from dataclasses import dataclass


@dataclass
class Invoice:
    id: str  # "inv_<n>"
    customer: str
    amount_cents: int
    status: str = "open"  # open | paid

    def to_dict(self) -> dict:
        return {"id": self.id, "customer": self.customer, "amount_cents": self.amount_cents,
                "status": self.status}
