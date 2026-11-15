"""quote-service: prices a basket line. GET /quote?sku=A100&qty=12 -> {"sku", "qty", "unit",
"discount", "total"}; GET /healthz.

Standard library only (the service's image is python:3.12-slim-bookworm plus this file)."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PRICES = {"A100": 4.00, "B200": 12.50, "C300": 0.80}


def discount_for(qty: int) -> float:
    """Volume discount (pricing rule PR-9: a second tier from 25 units)."""
    if qty >= 25:
        return 0.12
    if qty >= 10:
        return 0.05
    return 0.0


def quote(sku: str, qty: int) -> dict:
    unit = PRICES[sku]
    discount = discount_for(qty)
    return {"sku": sku, "qty": qty, "unit": unit, "discount": discount,
            "total": round(unit * qty * (1 - discount), 2)}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/healthz":
            return self._send(200, {"ok": True})
        if url.path != "/quote":
            return self._send(404, {"error": "not found"})
        q = parse_qs(url.query)
        sku = (q.get("sku") or [""])[0]
        try:
            qty = int((q.get("qty") or ["1"])[0])
        except ValueError:
            return self._send(400, {"error": "qty must be an integer"})
        if sku not in PRICES or qty < 1:
            return self._send(400, {"error": f"unknown sku {sku!r} or qty < 1"})
        return self._send(200, quote(sku, qty))

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"quote-service listening on {port}", flush=True)
    ThreadingHTTPServer(("", port), Handler).serve_forever()
