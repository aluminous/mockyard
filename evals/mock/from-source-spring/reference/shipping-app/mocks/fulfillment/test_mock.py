ORDER = {"orderId": "ord-1", "items": [{"sku": "KIT-1001", "quantity": 2}],
         "address": {"name": "A. Jansen", "street": "Damrak 1", "city": "Amsterdam",
                     "postalCode": "1012 LG", "country": "NL"}}


def test_create_then_get(client):
    created = client.post("/api/v1/shipments", json=ORDER)
    assert created.status_code == 201
    shipment = created.json()
    assert shipment["status"] == "CREATED" and "cancelledAt" not in shipment
    assert client.get(f"/api/v1/shipments/{shipment['id']}").json()["orderId"] == "ord-1"


def test_cancel_twice_is_a_conflict(client):
    sid = client.post("/api/v1/shipments", json=ORDER).json()["id"]
    cancelled = client.post(f"/api/v1/shipments/{sid}/cancel").json()
    assert cancelled["status"] == "CANCELLED" and "cancelledAt" in cancelled
    again = client.post(f"/api/v1/shipments/{sid}/cancel")
    assert again.status_code == 409 and again.json()["code"] == "INVALID_STATE"


def test_unknown_shipment(client):
    resp = client.get("/api/v1/shipments/shp-1")
    assert resp.status_code == 404
    assert resp.json() == {"code": "SHIPMENT_NOT_FOUND", "message": "Shipment shp-1 not found"}


def test_empty_items_is_a_validation_error(client):
    resp = client.post("/api/v1/shipments", json={**ORDER, "items": []})
    assert resp.status_code == 400
    assert resp.json()["fields"] == [{"field": "items", "message": "must not be empty"}]


def test_list_by_order(client):
    client.post("/api/v1/shipments", json=ORDER)
    page = client.get("/api/v1/shipments", params={"orderId": "ord-1", "page": 0, "size": 50}).json()
    assert page["page"]["totalElements"] == 1 and page["content"][0]["orderId"] == "ord-1"
