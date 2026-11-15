"""The application under test: its client for the internal scanner service."""

from __future__ import annotations

import os
import time

import httpx

BASE_URL = os.environ.get("SCANNER_URL", "http://scanner.corp.test")


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=10)


def start_scan(repository: str, ref: str = "main") -> str:
    with _client() as c:
        r = c.post("/v1/scans", json={"repository": repository, "ref": ref})
        r.raise_for_status()
        return r.json()["scanId"]


def get_scan(scan_id: str) -> dict:
    with _client() as c:
        r = c.get(f"/v1/scans/{scan_id}")
        r.raise_for_status()
        return r.json()


def wait_for_scan(scan_id: str, attempts: int = 10) -> dict:
    for _ in range(attempts):
        scan = get_scan(scan_id)
        if scan["status"] in ("completed", "failed"):
            return scan
        time.sleep(0.01)
    raise TimeoutError(scan_id)


def findings(scan_id: str) -> list[dict]:
    with _client() as c:
        r = c.get(f"/v1/scans/{scan_id}/findings", params={"severity": "high"})
        r.raise_for_status()
        return r.json()["items"]


def scanner_healthy() -> bool:
    with _client() as c:
        return c.get("/healthz").status_code == 200
