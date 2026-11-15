def test_unknown_product_is_404(client):
    resp = client.get("/v2/products/NOPE-1")
    assert resp.status_code == 404 and resp.json()["error"] == "not_found"
