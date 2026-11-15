def test_items(client):
    resp = client.get("/items")
    assert resp.status_code == 200 and resp.json()["items"] == ["apple", "pear"]
