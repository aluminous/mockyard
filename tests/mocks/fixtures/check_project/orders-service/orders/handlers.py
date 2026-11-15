# real service handlers (changed since the mock was stamped)
def create_order(body):
    return {"id": "o-1", "sku": body["sku"], "state": "new"}, 201


def get_order(order_id):
    return {"id": order_id, "sku": "x", "state": "new"}
