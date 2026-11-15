HEADERS = {"X-Api-Key": "pk_dev_4Rz8QmT2wLx9NbV7cKp3"}  # the dev instance's key, as the CLI sends it


def test_detail_with_the_cli_headers(client):
    assert client.get("/api/v1/parts/prt_0001", headers=HEADERS).json()["sku"] == "BRG-6204-2RS"


def test_every_page_lists_the_collection(client):
    pages = [client.get("/api/v1/parts", params={"page": n, "per_page": 5}).json() for n in (1, 2, 3)]
    ids = [p["id"] for page in pages for p in page["data"]]
    assert ids == [f"prt_{n:04d}" for n in range(1, 14)]
    assert pages[0]["total_pages"] == 3 and pages[2]["total"] == 13


def test_detail_of_a_part_on_the_last_page(client):
    part = client.get("/api/v1/parts/prt_0012").json()
    assert part["sku"] == "GRS-LITH-400" and part["stock"]["bins"] == []


def test_other_page_size(client):
    page = client.get("/api/v1/parts", params={"page": 1, "per_page": 20}).json()
    assert len(page["data"]) == 13 and page["total_pages"] == 1


def test_unknown_part_is_404(client):
    resp = client.get("/api/v1/parts/prt_0404")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "part_not_found"


def test_created_part_can_be_read_and_is_listed(client):
    resp = client.post("/api/v1/parts", json={"sku": "VLV-1", "name": "Valve", "supplier_id": "sup_022",
                                             "price_minor": 100})
    assert resp.status_code == 201
    part_id = resp.json()["id"]
    assert client.get(f"/api/v1/parts/{part_id}").json()["sku"] == "VLV-1"
    last = client.get("/api/v1/parts", params={"page": 3, "per_page": 5}).json()
    assert last["total"] == 14 and last["data"][-1]["id"] == part_id
