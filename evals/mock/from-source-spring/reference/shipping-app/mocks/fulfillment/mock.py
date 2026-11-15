"""Fulfillment service mock (from ShipmentController, ApiExceptionHandler, Shipment)."""

from datetime import UTC, datetime

from mockyard.mocks import Mock

mock = Mock("fulfillment", state={"shipments": {}, "seq": 100000})

BLANK = "must not be blank"


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _error(status, code, message, fields=None):
    body = {"code": code, "message": message}
    if fields is not None:
        body["fields"] = fields
    return body, status


def _validate(body):
    errors = []
    if not isinstance(body.get("orderId"), str) or not body["orderId"].strip():
        errors.append(("orderId", BLANK))
    items = body.get("items")
    if not isinstance(items, list) or not items:
        errors.append(("items", "must not be empty"))
    else:
        for i, item in enumerate(items):
            if not isinstance(item.get("sku"), str) or not item["sku"].strip():
                errors.append((f"items[{i}].sku", BLANK))
            if not isinstance(item.get("quantity"), int) or item["quantity"] < 1:
                errors.append((f"items[{i}].quantity", "must be greater than or equal to 1"))
    address = body.get("address")
    if not isinstance(address, dict):
        errors.append(("address", "must not be null"))
    else:
        for f in ("name", "street", "city", "postalCode", "country"):
            if not isinstance(address.get(f), str) or not address[f].strip():
                errors.append((f"address.{f}", BLANK))
    return [{"field": f, "message": m} for f, m in sorted(errors)]


def _get(shipment_id):
    return mock.state["shipments"].get(shipment_id)


def _not_found(shipment_id):
    return _error(404, "SHIPMENT_NOT_FOUND", f"Shipment {shipment_id} not found")


@mock.post("/api/v1/shipments")
async def create(request):
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "MALFORMED_REQUEST", "Request body is not valid JSON")
    fields = _validate(body)
    if fields:
        return _error(400, "VALIDATION_FAILED", "Request validation failed", fields)
    mock.state["seq"] += 1
    shipment_id = f"shp-{mock.state['seq']}"
    a = body["address"]
    shipment = {
        "id": shipment_id,
        "orderId": body["orderId"],
        "status": "CREATED",
        "items": [{"sku": i["sku"], "quantity": i["quantity"]} for i in body["items"]],
        "address": {k: a[k] for k in ("name", "street", "city", "postalCode", "country")},
        "createdAt": _now(),
    }
    mock.state["shipments"][shipment_id] = shipment
    return shipment, 201, {"Location": f"/api/v1/shipments/{shipment_id}"}


@mock.get("/api/v1/shipments/{shipment_id}")
def get_shipment(request, shipment_id: str):
    return _get(shipment_id) or _not_found(shipment_id)


@mock.get("/api/v1/shipments")
def list_shipments(request):
    order_id = request.query_params.get("orderId")
    page = int(request.query_params.get("page", "0"))
    size = int(request.query_params.get("size", "20"))
    found = sorted((s for s in mock.state["shipments"].values() if s["orderId"] == order_id),
                   key=lambda s: s["id"])
    pages = (len(found) + size - 1) // size if found else 0
    return {"content": found[page * size:(page + 1) * size],
            "page": {"number": page, "size": size, "totalElements": len(found), "totalPages": pages}}


@mock.post("/api/v1/shipments/{shipment_id}/cancel")
def cancel(request, shipment_id: str):
    shipment = _get(shipment_id)
    if shipment is None:
        return _not_found(shipment_id)
    if shipment["status"] != "CREATED":
        return _error(409, "INVALID_STATE",
                      f"Shipment {shipment_id} is {shipment['status']} and cannot cancel")
    shipment["status"] = "CANCELLED"
    shipment["cancelledAt"] = _now()
    return shipment
