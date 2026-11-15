"""Catalog service mock: cursor pagination and product lookup over the recorded products."""

import base64

from mockyard.mocks import Mock

from .catalog_data import PRODUCTS

mock = Mock("catalog")

CATEGORIES = {"garden", "kitchen", "tools"}


def _cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def _offset(cursor: str) -> int | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except ValueError:
        return None
    return int(raw[7:]) if raw.startswith("offset:") and raw[7:].isdigit() else None


@mock.get("/v2/products")
def list_products(request):
    q = request.query_params
    items = PRODUCTS
    if "category" in q:
        if q["category"] not in CATEGORIES:
            return mock.error(400, {"error": "bad_request", "message": f"unknown category {q['category']}"})
        items = [p for p in items if p["category"] == q["category"]]
    limit = int(q.get("limit", "20"))
    offset = _offset(q["cursor"]) if "cursor" in q else 0
    if offset is None:
        return mock.error(400, {"error": "bad_request", "message": "invalid cursor"})
    page = items[offset:offset + limit]
    more = offset + limit < len(items)
    return {"items": page, "nextCursor": _cursor(offset + limit) if more else None}


@mock.get("/v2/products/{sku}")
def get_product(request, sku: str):
    for product in PRODUCTS:
        if product["sku"] == sku and sku in ("KIT-1001", "GAR-2002"):  # only what was recorded
            return product
    return mock.error(404, {"error": "not_found", "message": f"product {sku} does not exist"})
