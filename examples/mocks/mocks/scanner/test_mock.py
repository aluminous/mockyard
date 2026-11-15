"""Self-tests built from the scanner service's documented examples."""


def test_scan_lifecycle(client):
    created = client.post("/v1/scans", json={"repository": "acme/app", "ref": "main"})
    assert created.status_code == 202
    scan_id = created.json()["scanId"]
    assert created.json() == {"scanId": scan_id, "status": "queued"}
    statuses = [client.get(f"/v1/scans/{scan_id}").json()["status"] for _ in range(3)]
    assert statuses == ["queued", "running", "completed"]
    findings = client.get(f"/v1/scans/{scan_id}/findings", params={"severity": "high"})
    assert [f["id"] for f in findings.json()["items"]] == ["F-1"]


def test_findings_before_completion_is_409(client):
    scan_id = client.post("/v1/scans", json={"repository": "acme/app"}).json()["scanId"]
    assert client.get(f"/v1/scans/{scan_id}/findings").status_code == 409


def test_missing_repository_is_422(client):
    assert client.post("/v1/scans", json={}).status_code == 422


def test_unknown_scan_is_404(mock):
    with mock.test_client() as client:
        assert client.get("/v1/scans/scan-99").status_code == 404

