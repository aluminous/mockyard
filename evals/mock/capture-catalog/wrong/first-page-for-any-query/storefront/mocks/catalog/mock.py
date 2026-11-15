"""Catalog service mock whose list replays recorded pages: a query that was not recorded gets
the first page again (the old generated replay), so a client following nextCursor loops."""

import base64

from mockyard.mocks import Mock

from .catalog_data import PRODUCTS

mock = Mock("catalog")

CATEGORIES = {"garden", "kitchen", "tools"}


def _cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def _page(items, offset, limit=4):
    more = offset + limit < len(items)
    return {"items": items[offset:offset + limit],
            "nextCursor": _cursor(offset + limit) if more else None}


RECORDED = {
    "limit=4": _page(PRODUCTS, 0),
    f"limit=4&cursor={_cursor(4)}": _page(PRODUCTS, 4),
    f"limit=4&cursor={_cursor(8)}": _page(PRODUCTS, 8),
    "limit=4&category=garden": _page([p for p in PRODUCTS if p["category"] == "garden"], 0),
    "limit=4&category=tools": _page([p for p in PRODUCTS if p["category"] == "tools"], 0),
}


@mock.get("/v2/products")
def list_products(request):
    return RECORDED.get(request.url.query) or RECORDED["limit=4"]


@mock.get("/v2/products/{sku}")
def get_product(request, sku: str):
    for product in PRODUCTS:
        if product["sku"] == sku:
            return product
    return mock.error(404, {"error": "not_found", "message": f"product {sku} does not exist"})
