"""Write the JSON resources billing-portal's Kotlin tests enqueue, from the real service.

    python evals/fixtures/invoicing-truth/export_fixtures.py [--check]

Each resource is what `server.py` answers to the request the matching test makes, from a fresh
store, so the caller's tests and the hidden truth cannot drift apart. `--check` compares
instead of writing (exit 1 on a difference).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from server import Store, cursor_after  # noqa: E402

OUT = HERE.parent / "billing-portal" / "src" / "test" / "resources" / "fixtures"
AUTH = {"authorization": "Bearer test-token"}

CREATE_BODY = {
    "customer_id": "cus_N4kT8a",
    "currency": "EUR",
    "due_date": "2026-12-15",
    "lines": [
        {"description": "Onboarding package", "quantity": 1, "unit_amount_minor": 120000},
        {"description": "Additional seats", "quantity": 5, "unit_amount_minor": 1500},
    ],
}

# resource file -> (method, target, body); one fresh store for the whole sequence
REQUESTS = [
    ("invoices-open-page-1.json", "GET", "/v3/invoices?status=OPEN&limit=2", None),
    ("invoices-open-page-2.json", "GET",
     f"/v3/invoices?status=OPEN&limit=2&cursor={cursor_after('inv_b2Fx9p')}", None),
    ("invoice-inv_7Hq2Lm.json", "GET", "/v3/invoices/inv_7Hq2Lm", None),
    ("invoice-created.json", "POST", "/v3/invoices", CREATE_BODY),
    ("problem-invoice-not-found.json", "GET", "/v3/invoices/inv_0000000", None),
]


def render() -> dict[str, str]:
    store = Store()
    out = {}
    for name, method, target, body in REQUESTS:
        _, data = store.handle(method, target, AUTH, body)
        out[name] = json.dumps(data, indent=2) + "\n"
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    files = render()
    bad = 0
    for name, text in files.items():
        path = OUT / name
        if args.check:
            if not path.exists() or path.read_text() != text:
                print(f"differs: {path}")
                bad += 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            print(f"wrote {path}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
