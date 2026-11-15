"""The real catalog service of the `mock/capture-catalog` case (standard library only).

Opaque to the agent under test: the runner starts it for a run and only its URL is given in
the prompt. `make_golden.py` runs it to produce the hidden golden responses, so the truth the
grader uses comes from this code having run.

    python server.py --port 18471
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = "2.14.1"

CATEGORIES = [
    {"name": "garden", "title": "Garden & outdoor"},
    {"name": "kitchen", "title": "Kitchen"},
    {"name": "tools", "title": "Tools & hardware"},
]

PRODUCTS = [
    {"sku": "KIT-1001", "name": "Chef's knife 20 cm", "category": "kitchen",
     "priceCents": 4900, "currency": "EUR", "tags": ["steel", "bestseller"],
     "stock": {"available": 12, "warehouse": "AMS-1"}},
    {"sku": "KIT-1002", "name": "Cast iron skillet", "category": "kitchen",
     "priceCents": 3599, "currency": "EUR", "tags": ["cast-iron"],
     "stock": {"available": 0, "warehouse": "AMS-1"}},
    {"sku": "KIT-1003", "name": "Pepper mill", "category": "kitchen",
     "priceCents": 1850, "currency": "EUR", "tags": [],
     "stock": {"available": 41, "warehouse": "RTM-2"}},
    {"sku": "GAR-2001", "name": "Garden hose 25 m", "category": "garden",
     "priceCents": 2995, "currency": "EUR", "tags": ["summer"],
     "stock": {"available": 7, "warehouse": "RTM-2"}},
    {"sku": "GAR-2002", "name": "Pruning shears", "category": "garden",
     "priceCents": 2250, "currency": "EUR", "tags": ["steel"],
     "stock": {"available": 19, "warehouse": "AMS-1"}},
    {"sku": "GAR-2003", "name": "Rain barrel 200 l", "category": "garden",
     "priceCents": 7900, "currency": "EUR", "tags": ["summer", "bulky"],
     "stock": {"available": 3, "warehouse": "RTM-2"}},
    {"sku": "TLS-3001", "name": "Cordless drill 18 V", "category": "tools",
     "priceCents": 12900, "currency": "EUR", "tags": ["battery"],
     "stock": {"available": 5, "warehouse": "AMS-1"}},
    {"sku": "TLS-3002", "name": "Spirit level 60 cm", "category": "tools",
     "priceCents": 1599, "currency": "EUR", "tags": [],
     "stock": {"available": 22, "warehouse": "RTM-2"}},
    {"sku": "TLS-3003", "name": "Socket set 46 pcs", "category": "tools",
     "priceCents": 5450, "currency": "EUR", "tags": ["bestseller"],
     "stock": {"available": 9, "warehouse": "AMS-1"}},
    {"sku": "TLS-3004", "name": "Utility knife", "category": "tools",
     "priceCents": 899, "currency": "EUR", "tags": ["steel"],
     "stock": {"available": 64, "warehouse": "AMS-1"}},
]

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
SKU = re.compile(r"^/v2/products/([^/]+)$")


def cursor_for(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def offset_of(cursor: str) -> int | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if not raw.startswith("offset:") or not raw[7:].isdigit():
        return None
    return int(raw[7:])


def handle(method: str, target: str, headers: dict[str, str]) -> tuple[int, dict]:
    """Pure request -> (status, JSON body). Shared by the HTTP server and make_golden.py."""
    parts = urlsplit(target)
    path, query = parts.path, parse_qs(parts.query)
    if method != "GET":
        return 405, {"error": "method_not_allowed", "message": f"{method} is not supported"}
    if path == "/healthz":
        return 200, {"status": "ok", "version": VERSION}
    if not path.startswith("/v2/"):
        return 404, {"error": "not_found", "message": f"no route {path}"}
    auth = headers.get("authorization", "")
    if not auth.startswith("Bearer cat_"):
        return 401, {"error": "unauthorized", "message": "a catalog bearer token is required"}
    if path == "/v2/categories":
        return 200, {"categories": CATEGORIES}
    if path == "/v2/products":
        items = PRODUCTS
        category = query.get("category", [None])[0]
        if category is not None:
            if category not in {c["name"] for c in CATEGORIES}:
                return 400, {"error": "bad_request", "message": f"unknown category {category}"}
            items = [p for p in items if p["category"] == category]
        limit_raw = query.get("limit", [str(DEFAULT_LIMIT)])[0]
        if not limit_raw.isdigit() or not 1 <= int(limit_raw) <= MAX_LIMIT:
            return 400, {"error": "bad_request", "message": f"limit must be 1..{MAX_LIMIT}"}
        limit = int(limit_raw)
        offset = 0
        if "cursor" in query:
            offset = offset_of(query["cursor"][0])
            if offset is None:
                return 400, {"error": "bad_request", "message": "invalid cursor"}
        page = items[offset:offset + limit]
        more = offset + limit < len(items)
        return 200, {"items": page, "nextCursor": cursor_for(offset + limit) if more else None}
    match = SKU.match(path)
    if match:
        sku = match.group(1)
        for product in PRODUCTS:
            if product["sku"] == sku:
                return 200, product
        return 404, {"error": "not_found", "message": f"product {sku} does not exist"}
    return 404, {"error": "not_found", "message": f"no route {path}"}


class Handler(BaseHTTPRequestHandler):
    server_version = "catalog/" + VERSION

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def _serve(self, method: str) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        status, body = handle(method, self.path, headers)
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Request-Id", headers.get("x-request-id", "none"))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("catalog: " + (fmt % args) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18471)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"catalog listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
