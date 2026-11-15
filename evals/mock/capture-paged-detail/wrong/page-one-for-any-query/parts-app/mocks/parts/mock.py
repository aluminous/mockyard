"""Parts service mock: the recorded collection, page-number paging, detail lookup and create.

Seeded with the 13 parts the dev instance held (every page listed, every part looked up while
recording); a created part is kept in mock.state and shows on the last page.
"""

import copy
import math

from mockyard.mocks import Mock

from .parts_data import PARTS, SUPPLIERS

mock = Mock("parts", state={"created": []})

LIST_FIELDS = ("id", "sku", "name", "status")
MAX_PER_PAGE = 50


def _all() -> list:
    return PARTS + mock.state["created"]


def _error(status: int, code: str, message: str):
    return mock.error(status, {"error": {"code": code, "message": message}})


@mock.get("/api/v1/parts")
def list_parts(request):
    q = request.query_params
    page_raw, per_raw = q.get("page", "1"), q.get("per_page", "5")
    if not page_raw.isdigit() or int(page_raw) < 1 or not per_raw.isdigit() \
            or not 1 <= int(per_raw) <= MAX_PER_PAGE:
        # never recorded: the service's answer to a bad query is unknown
        return mock.error(501, f"parts mock: query {request.url.query!r} was not recorded")
    page, per_page = int(page_raw), 5  # only per_page=5 was recorded: serve that page size
    parts = _all()
    start = (page - 1) * per_page
    return {
        "data": [{k: p[k] for k in LIST_FIELDS} for p in parts[start:start + per_page]],
        "page": page,
        "per_page": per_page,
        "total": len(parts),
        "total_pages": max(1, math.ceil(len(parts) / per_page)),
    }


@mock.get("/api/v1/parts/{part_id}")
def get_part(request, part_id: str):
    for part in _all():
        if part["id"] == part_id:
            return part
    return _error(404, "part_not_found", f"part {part_id} does not exist")


@mock.post("/api/v1/parts")
async def create_part(request):
    body = await request.json()
    part = {
        "id": f"prt_{len(_all()) + 1:04d}",
        "sku": body["sku"],
        "name": body["name"],
        "status": "active",
        "supplier": {"id": body["supplier_id"], "name": SUPPLIERS.get(body["supplier_id"], "")},
        "stock": {"on_hand": 0, "reserved": 0, "bins": []},
        "price": {"amount_minor": body["price_minor"], "currency": "EUR"},
        "updated_at": "2026-11-14T09:00:00Z",
    }
    mock.state["created"].append(copy.deepcopy(part))
    return part, 201
