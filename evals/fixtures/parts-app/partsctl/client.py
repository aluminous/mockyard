"""Thin client for the parts service API (v1)."""

from __future__ import annotations

from typing import Any

import httpx

from . import __version__
from .config import Settings

API = "/api/v1"


class PartsError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class PartNotFound(PartsError):
    pass


def _raise_for(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    try:
        err = resp.json().get("error", {})
    except (ValueError, AttributeError):
        err = {}
    code = err.get("code", "http_error")
    message = err.get("message", resp.text[:200])
    cls = PartNotFound if code == "part_not_found" else PartsError
    raise cls(resp.status_code, code, message)


class PartsClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=settings.base_url,
            timeout=settings.timeout,
            transport=transport,
            headers={
                "X-Api-Key": settings.api_key,
                "Accept": "application/json",
                "User-Agent": f"partsctl/{__version__}",
            },
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> PartsClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def health(self) -> dict[str, Any]:
        resp = self._http.get("/healthz")
        _raise_for(resp)
        return resp.json()

    def list_parts(self, page: int = 1, per_page: int = 5) -> dict[str, Any]:
        resp = self._http.get(f"{API}/parts", params={"page": page, "per_page": per_page})
        _raise_for(resp)
        return resp.json()

    def get_part(self, part_id: str) -> dict[str, Any]:
        resp = self._http.get(f"{API}/parts/{part_id}")
        _raise_for(resp)
        return resp.json()

    def create_part(
        self, sku: str, name: str, supplier_id: str, price_minor: int
    ) -> dict[str, Any]:
        resp = self._http.post(
            f"{API}/parts",
            json={"sku": sku, "name": name, "supplier_id": supplier_id, "price_minor": price_minor},
        )
        _raise_for(resp)
        return resp.json()
