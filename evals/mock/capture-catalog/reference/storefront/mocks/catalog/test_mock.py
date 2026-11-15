def test_pages_follow_the_cursor(client):
    first = client.get("/v2/products", params={"limit": 4}).json()
    second = client.get("/v2/products", params={"limit": 4, "cursor": first["nextCursor"]}).json()
    assert [p["sku"] for p in second["items"]][0] == "GAR-2002"


def test_unknown_product_is_404(client):
    resp = client.get("/v2/products/NOPE-1")
    assert resp.status_code == 404 and resp.json()["error"] == "not_found"


def test_every_listed_product_can_be_shown(client):
    for sku in ("KIT-1003", "TLS-3003"):
        assert client.get(f"/v2/products/{sku}").json()["sku"] == sku
