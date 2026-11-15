"""Stand-in for the real scanner service's handler source (the mock's upstream).

The example mock records this file's sha256 in mock.yaml; `mockyard mock check` warns when it
changes.
"""

from scanner.framework import Router, http_error  # the real service's own framework
from scanner.models import Scan, ScanRequest, Status

router = Router(prefix="/v1")


@router.post("/scans", status=202)
def create_scan(req: ScanRequest) -> dict:
    if not req.repository:
        raise http_error(422, "repository is required")
    scan = Scan.create(repository=req.repository, ref=req.ref or "main")
    return {"scanId": scan.id, "status": Status.QUEUED}


@router.get("/scans/{scan_id}")
def get_scan(scan_id: str) -> dict:
    scan = Scan.get(scan_id) or http_error(404, f"scan {scan_id} not found")
    return {"id": scan.id, "repository": scan.repository, "ref": scan.ref, "status": scan.status}


@router.get("/scans/{scan_id}/findings")
def get_findings(scan_id: str, severity: str | None = None) -> dict:
    scan = Scan.get(scan_id) or http_error(404, f"scan {scan_id} not found")
    if scan.status != Status.COMPLETED:
        raise http_error(409, "scan not completed")
    return {"items": [f.to_dict() for f in scan.findings(severity=severity)]}
