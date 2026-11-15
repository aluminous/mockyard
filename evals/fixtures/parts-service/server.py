"""The real parts service of the `mock/capture-paged-detail` case (standard library only).

Opaque to the agent under test: the runner starts it for a run and only its URL is given in
the prompt. `evals/run.py --make-golden` runs it to produce the hidden golden responses, so the
truth the grader uses comes from this code having run.

The list endpoint is paged by page number and its items carry fewer fields than the detail
endpoint (supplier, stock, price), so a mock cannot answer a detail it never saw from a list.
Creating a part appends it to the collection (the list's total grows, it shows on the last
page). Everything is deterministic: no clock values, ids are sequential.

    python server.py --port 18491
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = "4.2.0"
API_KEY_PREFIX = "pk_dev_"
DEFAULT_PER_PAGE = 5
MAX_PER_PAGE = 50

SUPPLIERS = {
    "sup_017": "Nordhaven Bearings",
    "sup_022": "Kestrel Fluid Power",
    "sup_031": "Brightline Electrical",
    "sup_044": "Ortega Fasteners",
}


def _part(n, sku, name, status, supplier, on_hand, reserved, bins, price, updated):
    return {
        "id": f"prt_{n:04d}",
        "sku": sku,
        "name": name,
        "status": status,
        "supplier": {"id": supplier, "name": SUPPLIERS[supplier]},
        "stock": {"on_hand": on_hand, "reserved": reserved, "bins": bins},
        "price": {"amount_minor": price, "currency": "EUR"},
        "updated_at": updated,
    }


SEED = [
    _part(1, "BRG-6204-2RS", "Deep groove ball bearing 6204", "active", "sup_017", 240, 12,
          ["A-01-03", "A-01-04"], 385, "2026-10-02T08:14:00Z"),
    _part(2, "BRG-6305-ZZ", "Deep groove ball bearing 6305", "active", "sup_017", 96, 0,
          ["A-01-05"], 612, "2026-10-02T08:14:00Z"),
    _part(3, "SEL-35x52x7", "Radial shaft seal 35x52x7", "backordered", "sup_022", 0, 0,
          [], 214, "2026-09-28T13:40:00Z"),
    _part(4, "HYD-HOSE-08-1M", "Hydraulic hose DN8, 1 m", "active", "sup_022", 58, 6,
          ["C-04-01"], 2290, "2026-10-11T07:05:00Z"),
    _part(5, "HYD-CPL-QR12", "Quick-release coupling 1/2\"", "active", "sup_022", 33, 3,
          ["C-04-02", "C-05-01"], 1745, "2026-10-11T07:05:00Z"),
    _part(6, "ELC-CNT-24V", "Contactor 24 V DC, 3 pole", "active", "sup_031", 41, 2,
          ["E-02-07"], 3890, "2026-09-30T16:22:00Z"),
    _part(7, "ELC-FUSE-10A", "Cartridge fuse 10 A gG", "active", "sup_031", 1200, 150,
          ["E-01-01"], 95, "2026-10-05T09:00:00Z"),
    _part(8, "ELC-PRX-M12", "Inductive proximity sensor M12", "discontinued", "sup_031", 7, 0,
          ["E-03-02"], 5420, "2026-08-19T11:31:00Z"),
    _part(9, "FST-M8x30-A2", "Hex bolt M8x30 A2 (100)", "active", "sup_044", 64, 4,
          ["F-01-02"], 1380, "2026-10-01T10:45:00Z"),
    _part(10, "FST-M10-NYL", "Nyloc nut M10 (100)", "active", "sup_044", 88, 0,
          ["F-01-03"], 940, "2026-10-01T10:45:00Z"),
    _part(11, "BLT-SPZ-1250", "V-belt SPZ 1250", "active", "sup_017", 19, 1,
          ["B-02-01"], 1675, "2026-09-25T14:10:00Z"),
    _part(12, "GRS-LITH-400", "Lithium grease cartridge 400 g", "backordered", "sup_022", 0,
          0, [], 1150, "2026-10-09T12:00:00Z"),
    _part(13, "MTR-ENC-1024", "Rotary encoder 1024 ppr", "active", "sup_031", 5, 1,
          ["E-04-01", "E-04-02"], 18900, "2026-10-12T15:55:00Z"),
]

LIST_FIELDS = ("id", "sku", "name", "status")
PART = re.compile(r"^/api/v1/parts/([^/]+)$")
STATUSES = {"active", "backordered", "discontinued"}
CREATED_AT = "2026-11-14T09:00:00Z"


def error(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"error": {"code": code, "message": message}}


class Store:
    """The collection; one per server process (reset by restarting it)."""

    def __init__(self) -> None:
        self.parts = copy.deepcopy(SEED)
        self.lock = threading.Lock()

    def handle(self, method: str, target: str, headers: dict[str, str],
               body: bytes) -> tuple[int, dict]:
        """Pure request -> (status, JSON body)."""
        parts = urlsplit(target)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/healthz" and method == "GET":
            return 200, {"status": "ok", "version": VERSION}
        if not path.startswith("/api/v1/"):
            return error(404, "route_not_found", f"no route {method} {path}")
        if not headers.get("x-api-key", "").startswith(API_KEY_PREFIX):
            return error(401, "unauthorized", "a valid X-Api-Key header is required")
        with self.lock:
            if path == "/api/v1/parts" and method == "GET":
                return self.list(query)
            if path == "/api/v1/parts" and method == "POST":
                return self.create(body)
            match = PART.match(path)
            if match and method == "GET":
                for p in self.parts:
                    if p["id"] == match.group(1):
                        return 200, p
                return error(404, "part_not_found", f"part {match.group(1)} does not exist")
        return error(404, "route_not_found", f"no route {method} {path}")

    def list(self, query: dict[str, list[str]]) -> tuple[int, dict]:
        page_raw = query.get("page", ["1"])[0]
        per_raw = query.get("per_page", [str(DEFAULT_PER_PAGE)])[0]
        if not page_raw.isdigit() or int(page_raw) < 1:
            return error(400, "invalid_query", "page must be a positive integer")
        if not per_raw.isdigit() or not 1 <= int(per_raw) <= MAX_PER_PAGE:
            return error(400, "invalid_query", f"per_page must be 1..{MAX_PER_PAGE}")
        page, per_page = int(page_raw), int(per_raw)
        total = len(self.parts)
        start = (page - 1) * per_page
        items = [{k: p[k] for k in LIST_FIELDS} for p in self.parts[start:start + per_page]]
        return 200, {
            "data": items,
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, math.ceil(total / per_page)),
        }

    def create(self, raw: bytes) -> tuple[int, dict]:
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return error(400, "invalid_body", "body must be JSON")
        if not isinstance(body, dict):
            return error(400, "invalid_body", "body must be a JSON object")
        missing = [k for k in ("sku", "name", "supplier_id", "price_minor") if k not in body]
        if missing:
            return error(422, "validation_failed", f"missing field(s): {', '.join(missing)}")
        if body["supplier_id"] not in SUPPLIERS:
            return error(422, "validation_failed", f"unknown supplier {body['supplier_id']}")
        if any(p["sku"] == body["sku"] for p in self.parts):
            return error(409, "sku_exists", f"a part with sku {body['sku']} already exists")
        if not isinstance(body["price_minor"], int) or body["price_minor"] < 0:
            return error(422, "validation_failed", "price_minor must be a non-negative integer")
        part = {
            "id": f"prt_{len(self.parts) + 1:04d}",
            "sku": str(body["sku"]),
            "name": str(body["name"]),
            "status": "active",
            "supplier": {"id": body["supplier_id"], "name": SUPPLIERS[body["supplier_id"]]},
            "stock": {"on_hand": 0, "reserved": 0, "bins": []},
            "price": {"amount_minor": body["price_minor"], "currency": "EUR"},
            "updated_at": CREATED_AT,
        }
        self.parts.append(part)
        return 201, part


STORE = Store()


class Handler(BaseHTTPRequestHandler):
    server_version = "parts/" + VERSION

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._serve("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._serve("DELETE")

    def _serve(self, method: str) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        length = int(headers.get("content-length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        status, payload = STORE.handle(method, self.path, headers, body)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("parts: " + (fmt % args) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18491)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"parts listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
