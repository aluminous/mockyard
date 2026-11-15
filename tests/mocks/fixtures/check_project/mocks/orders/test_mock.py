def test_create(client):
    r = client.post("/v1/orders", json={"sku": "abc"})
    assert r.status_code == 201


def test_get(client):
    assert client.get("/v1/orders/o-1").json()["state"] == "new"
