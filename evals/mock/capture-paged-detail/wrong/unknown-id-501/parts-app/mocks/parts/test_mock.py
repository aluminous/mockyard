def test_every_page_lists_the_collection(client):
    pages = [client.get("/api/v1/parts", params={"page": n, "per_page": 5}).json() for n in (1, 2, 3)]
    ids = [p["id"] for page in pages for p in page["data"]]
    assert ids == [f"prt_{n:04d}" for n in range(1, 14)]


def test_unknown_part_is_not_guessed(client):
    assert client.get("/api/v1/parts/prt_0404").status_code == 501
