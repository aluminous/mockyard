TOKEN = "cat_live_9Qm4TzX7vR2pLw8KdN3s"


def test_unknown_product_is_404(client):
    resp = client.get("/v2/products/NOPE-1", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404
