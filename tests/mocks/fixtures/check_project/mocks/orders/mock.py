from mockyard.mocks import Mock

mock = Mock("orders")


@mock.post("/v1/orders")
async def create_order(request):
    body = await request.json()
    return {"id": "o-1", "sku": body["sku"], "state": 7}, 201


@mock.get("/v1/orders/{order_id}")
def get_order(request, order_id: str):
    return {"id": order_id, "sku": "x", "state": "new"}


@mock.put("/v1/orders/{order_id}/notes")
def put_notes(request, order_id: str):
    return None
