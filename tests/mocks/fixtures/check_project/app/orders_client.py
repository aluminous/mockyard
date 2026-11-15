import httpx

client = httpx.Client(base_url="http://orders")


def create_order(sku):
    return client.post("/v1/orders", json={"sku": sku}).json()


def get_order(order_id):
    return client.get(f"/v1/orders/{order_id}").json()


def cancel_order(order_id):
    return client.delete(f"/v1/orders/{order_id}").status_code
