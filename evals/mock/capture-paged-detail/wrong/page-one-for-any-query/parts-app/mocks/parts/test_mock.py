def test_every_page_lists_the_collection(client):
    pages = [client.get("/api/v1/parts", params={"page": n, "per_page": 5}).json() for n in (1, 2, 3)]
    ids = [p["id"] for page in pages for p in page["data"]]
    assert ids == [f"prt_{n:04d}" for n in range(1, 14)]
    assert pages[0]["total_pages"] == 3 and pages[2]["total"] == 13


def test_detail_of_a_part_on_the_last_page(client):
    part = client.get("/api/v1/parts/prt_0012").json()
    assert part["sku"] == "GRS-LITH-400" and part["stock"]["bins"] == []


def test_unknown_part_is_404(client):
    resp = client.get("/api/v1/parts/prt_0404")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "part_not_found"
