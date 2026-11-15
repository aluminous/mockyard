def test_every_listed_product_can_be_shown(client):
    for sku in ("KIT-1003", "TLS-3003"):
        assert client.get(f"/v2/products/{sku}").json()["sku"] == sku
