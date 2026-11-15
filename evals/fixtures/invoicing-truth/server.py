"""The real invoicing API behind the `mock/caller-only-openapi` case (standard library only).

Never copied into a workspace: the agent only gets the caller (`billing-portal/`), its tests
and the published API description. This service is the truth twice over:

* `export_fixtures.py` writes the JSON resources the caller's Kotlin tests enqueue
  (`billing-portal/src/test/resources/fixtures/`) from `handle()`, so the tests show what this
  service really answers;
* `evals/run.py --make-golden --case caller-only-openapi` runs it to produce the hidden golden
  responses.

    python server.py --port 18495
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = "3.1.4"
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CURRENCIES = ("EUR", "USD", "GBP")
STATUSES = ("DRAFT", "OPEN", "PAID", "VOID", "OVERDUE")


def _money(amount: int, currency: str) -> dict:
    return {"amount_minor": amount, "currency": currency}


def _invoice(iid: str, number: str, customer: str, status: str, currency: str,
             lines: list[tuple[str, int, int]], *, paid: int = 0, issued_at: str | None,
             due_date: str | None) -> dict:
    total = sum(q * unit for _, q, unit in lines)
    due = 0 if status in ("PAID", "VOID") else total - paid
    return {
        "id": iid,
        "number": number,
        "customer_id": customer,
        "status": status,
        "currency": currency,
        "total": _money(total, currency),
        "amount_due": _money(due, currency),
        "issued_at": issued_at,
        "due_date": due_date,
        "lines": [
            {"description": d, "quantity": q, "unit_amount": _money(unit, currency)}
            for d, q, unit in lines
        ],
    }


SEED = [
    _invoice("inv_7Hq2Lm", "INV-2026-0091", "cus_N4kT8a", "OPEN", "EUR",
             [("Platform subscription (October)", 1, 249000), ("Additional seats", 12, 1500)],
             issued_at="2026-10-01T08:00:00Z", due_date="2026-10-31"),
    _invoice("inv_b2Fx9p", "INV-2026-0094", "cus_Qa71Zr", "OPEN", "EUR",
             [("Implementation workshop", 2, 180000)],
             issued_at="2026-10-03T09:30:00Z", due_date="2026-11-02"),
    _invoice("inv_Rk4sWz", "INV-2026-0097", "cus_N4kT8a", "OPEN", "EUR",
             [("Usage overage (September)", 3400, 12), ("Priority support", 1, 45000)],
             paid=20000, issued_at="2026-10-06T07:15:00Z", due_date="2026-11-05"),
    _invoice("inv_Ue8yJd", "INV-2026-0099", "cus_Hm3Vq0", "OPEN", "USD",
             [("Platform subscription (October)", 1, 199000)],
             issued_at="2026-10-07T13:00:00Z", due_date="2026-11-06"),
    _invoice("inv_3LpQ0c", "INV-2026-0083", "cus_Qa71Zr", "PAID", "EUR",
             [("Platform subscription (September)", 1, 249000)],
             issued_at="2026-09-01T08:00:00Z", due_date="2026-10-01"),
    _invoice("inv_Wd5Nt2", "INV-2026-0079", "cus_Hm3Vq0", "OVERDUE", "USD",
             [("Data migration", 1, 320000)],
             issued_at="2026-08-20T10:00:00Z", due_date="2026-09-19"),
    _invoice("inv_Za9Ke1", "INV-2026-0101", "cus_N4kT8a", "DRAFT", "EUR",
             [("Training day", 1, 95000)], issued_at=None, due_date=None),
    _invoice("inv_Ty6Bo4", "INV-2026-0088", "cus_Lp2Xc7", "VOID", "GBP",
             [("Consulting", 4, 85000)],
             issued_at="2026-09-12T11:45:00Z", due_date="2026-10-12"),
]

INVOICE_PATH = re.compile(r"^/v3/invoices/([^/]+)$")
CUSTOMER_ID = re.compile(r"^cus_[A-Za-z0-9]{6}$")
ID_ALPHABET = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def cursor_after(invoice_id: str) -> str:
    return base64.urlsafe_b64encode(f"after:{invoice_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    return raw[6:] if raw.startswith("after:") else None


def problem(status: int, title: str, detail: str, instance: str, kind: str) -> tuple[int, dict]:
    return status, {
        "type": f"https://api.acme.test/problems/{kind}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
    }


class Store:
    """In-memory invoices; a fresh store per server (and per fixture export)."""

    def __init__(self) -> None:
        self.invoices = copy.deepcopy(SEED)
        self.created = 0
        self.lock = threading.Lock()

    def new_id(self) -> tuple[str, str]:
        self.created += 1
        n = 31_000_000_007 + self.created * 7_919_773
        chars = ""
        while n:
            n, r = divmod(n, len(ID_ALPHABET))
            chars = ID_ALPHABET[r] + chars
        return f"inv_{chars[-6:].rjust(6, '0')}", f"INV-2026-{101 + self.created:04d}"

    def handle(self, method: str, target: str, headers: dict[str, str],
               body: object = None) -> tuple[int, dict]:
        with self.lock:
            return self._handle(method, target, headers, body)

    def _handle(self, method: str, target: str, headers: dict[str, str],
                body: object) -> tuple[int, dict]:
        parts = urlsplit(target)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/healthz" and method == "GET":  # undocumented readiness probe
            return 200, {"status": "ok", "version": VERSION}
        if not headers.get("authorization", "").startswith("Bearer "):
            return problem(401, "Unauthorized", "a bearer token is required", path,
                           "unauthorized")
        if path == "/v3/invoices" and method == "GET":
            return self.list_invoices(query, path)
        if path == "/v3/invoices" and method == "POST":
            return self.create_invoice(body, path)
        m = INVOICE_PATH.match(path)
        if m and method == "GET":
            for inv in self.invoices:
                if inv["id"] == m.group(1):
                    return 200, inv
            return problem(404, "Invoice not found", f"No invoice with id {m.group(1)}.", path,
                           "not-found")
        return problem(404, "Not Found", f"No route for {method} {path}.", path, "not-found")

    def list_invoices(self, query: dict[str, list[str]], path: str) -> tuple[int, dict]:
        items = self.invoices
        status = query.get("status", [None])[0]
        if status is not None:
            if status not in STATUSES:
                return problem(422, "Invalid request", f"status must be one of "
                               f"{', '.join(STATUSES)}", path, "validation")
            items = [i for i in items if i["status"] == status]
        customer = query.get("customer_id", [None])[0]
        if customer is not None:
            items = [i for i in items if i["customer_id"] == customer]
        raw = query.get("limit", [str(DEFAULT_LIMIT)])[0]
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_LIMIT:
            return problem(422, "Invalid request", f"limit must be 1..{MAX_LIMIT}", path,
                           "validation")
        limit = int(raw)
        start = 0
        if "cursor" in query:
            after = decode_cursor(query["cursor"][0])
            ids = [i["id"] for i in items]
            if after is None or after not in ids:
                return problem(422, "Invalid request", "cursor is not valid for this query",
                               path, "validation")
            start = ids.index(after) + 1
        page = items[start:start + limit]
        more = start + limit < len(items)
        return 200, {
            "items": page,
            "next_cursor": cursor_after(page[-1]["id"]) if more and page else None,
            "has_more": more,
        }

    def create_invoice(self, body: object, path: str) -> tuple[int, dict]:
        errors = []
        if not isinstance(body, dict):
            body = {}
            errors.append("body must be a JSON object")
        customer = body.get("customer_id")
        currency = body.get("currency")
        lines = body.get("lines")
        if not isinstance(customer, str) or not CUSTOMER_ID.match(customer):
            errors.append("customer_id must look like cus_XXXXXX")
        if currency not in CURRENCIES:
            errors.append(f"currency must be one of {', '.join(CURRENCIES)}")
        if not isinstance(lines, list) or not lines:
            errors.append("lines must have at least one line")
            lines = []
        parsed = []
        for n, line in enumerate(lines):
            if (not isinstance(line, dict) or not isinstance(line.get("description"), str)
                    or not isinstance(line.get("quantity"), int) or line["quantity"] < 1
                    or not isinstance(line.get("unit_amount_minor"), int)
                    or line["unit_amount_minor"] < 0):
                errors.append(f"lines[{n}] needs description, quantity >= 1 and "
                              "unit_amount_minor >= 0")
                continue
            parsed.append((line["description"], line["quantity"], line["unit_amount_minor"]))
        if errors:
            return problem(422, "Invalid request", "; ".join(errors), path, "validation")
        iid, number = self.new_id()
        inv = _invoice(iid, number, customer, "DRAFT", currency, parsed, issued_at=None,
                       due_date=body.get("due_date"))
        self.invoices.append(inv)
        return 201, inv


class Handler(BaseHTTPRequestHandler):
    server_version = "invoicing/" + VERSION
    store: Store

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._serve("DELETE")

    def _serve(self, method: str) -> None:
        headers = {k.lower(): v for k, v in self.headers.items()}
        length = int(headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        status, data = self.store.handle(method, self.path, headers, body)
        out = json.dumps(data).encode()
        self.send_response(status)
        ctype = "application/problem+json" if status >= 400 else "application/json"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("invoicing: " + (fmt % args) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18495)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    Handler.store = Store()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"invoicing listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
