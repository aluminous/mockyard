"""Mock of the internal scanner service (derived from scanner-service/scanner/routes.py).

Minimal state machine: a scan is queued on creation and advances one step per GET
(queued -> running -> completed), so the application's polling loop finishes quickly without
anyone sleeping.
"""

from mockyard.mocks import Mock

from .findings import by_severity

mock = Mock("scanner", state={"scans": {}})

NEXT_STATUS = {"queued": "running", "running": "completed", "completed": "completed"}


@mock.post("/v1/scans")
async def create_scan(request):
    body = await request.json()
    if not body.get("repository"):
        return mock.error(422, "repository is required")
    scan_id = mock.state.next_id("scan")
    mock.state["scans"][scan_id] = {
        "id": scan_id,
        "repository": body["repository"],
        "ref": body.get("ref") or "main",
        "status": "queued",
    }
    return {"scanId": scan_id, "status": "queued"}, 202


@mock.get("/v1/scans/{scan_id}")
def get_scan(request, scan_id: str):
    scan = mock.state["scans"].get(scan_id)
    if scan is None:
        return mock.not_found(f"scan {scan_id} not found")
    current = dict(scan)
    scan["status"] = NEXT_STATUS[scan["status"]]
    return current


@mock.get("/v1/scans/{scan_id}/findings")
def get_findings(request, scan_id: str):
    scan = mock.state["scans"].get(scan_id)
    if scan is None:
        return mock.not_found(f"scan {scan_id} not found")
    if scan["status"] != "completed":
        return mock.error(409, "scan not completed")
    return {"items": by_severity(request.query_params.get("severity"))}
