"""Follows docs/workflows/add-a-mock.md end to end for a small fake dependency.

The "agent" here only reads the two fixture source trees and uses the commands the guide
documents (grep, `mockyard mock new/stamp/check/run/calls/coverage`, the application's tests).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

from mockyard.mocks.cli import main

from .test_cli import start_run, stop

FIXTURES = Path(__file__).parent / "fixtures" / "walkthrough"
GUIDE = Path(__file__).resolve().parents[2] / "docs" / "workflows" / "add-a-mock.md"


def mock_cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def app_tests(app: Path, url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BILLING_URL": url, "PYTHONPATH": str(app)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=app, env=env, capture_output=True, text=True, timeout=60,
    )


def test_guide_documents_the_commands_used_here():
    guide = GUIDE.read_text()
    for command in ("mockyard mock scan", "--write", "mockyard mock new", "--strict",
                    "mockyard mock stamp", "mockyard mock check",
                    "mockyard mock run --detach --reload", "mockyard mock calls", "--unmatched",
                    "mockyard mock coverage", "/_/<name>", "grep -rnE"):
        assert command in guide, command


def test_add_a_mock_walkthrough(tmp_path, capsys, monkeypatch):
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    app = tmp_path / "shop-app"
    monkeypatch.chdir(app)

    # 1. find every call site: scan, then verify against the guide's grep
    code, scanned = mock_cli(capsys, "scan", "shop/", "--name", "billing",
                             "--base-url-hint", "BILLING_URL")
    assert code == 0 and scanned["unresolved"] == []
    proposed = {(p["method"], p["path"]): p for p in scanned["proposals"]}
    assert set(proposed) == {
        ("POST", "/v2/invoices"), ("POST", "/v2/invoices/{invoice_id}/pay"),
        ("GET", "/v2/invoices/{invoice_id}"), ("GET", "/v2/ready"),
    }
    assert {m["file"] for m in scanned["mentions"]} >= {"shop/billing_client.py"}
    grep = subprocess.run(
        ["grep", "-rnE", r"\.(get|post|put|patch|delete|head|request|send)\(", "shop/"],
        capture_output=True, text=True, check=True,
    ).stdout
    grep_sites = {":".join(line.split(":", 2)[:2]) for line in grep.splitlines()
                  if '"/v2/' in line}
    assert grep_sites == {p["source"] for p in scanned["proposals"]}  # nothing missed

    # 2. read the dependency (handlers, models, tests): shapes used below come from there
    upstream = tmp_path / "billing-service" / "billing"
    assert "inv_1" in (upstream / "tests" / "test_api.py").read_text()

    # 3. scaffold
    code, out = mock_cli(capsys, "new", "billing", "--hostname", "billing.internal")
    assert code == 0
    folder = Path(out["folder"])

    # 4. minimum state machine (first draft: no readiness endpoint yet)
    (folder / "mock.py").write_text(textwrap.dedent('''\
        """Billing mock, derived from billing-service/billing/api.py and models.py."""
        from mockyard.mocks import Mock

        mock = Mock("billing", state={"invoices": {}})


        @mock.post("/v2/invoices")
        async def create_invoice(request):
            body = await request.json()
            invoice_id = f"inv_{mock.state.next_id()}"
            invoice = {"id": invoice_id, "customer": body["customer"],
                       "amount_cents": body["amount_cents"], "status": "open"}
            mock.state["invoices"][invoice_id] = invoice
            return {"invoice": invoice}, 201


        @mock.get("/v2/invoices/{invoice_id}")
        def get_invoice(request, invoice_id: str):
            invoice = mock.state["invoices"].get(invoice_id)
            if invoice is None:
                return mock.not_found(f"invoice {invoice_id} not found")
            return {"invoice": invoice}


        @mock.post("/v2/invoices/{invoice_id}/pay")
        def pay_invoice(request, invoice_id: str):
            invoice = mock.state["invoices"].get(invoice_id)
            if invoice is None:
                return mock.not_found(f"invoice {invoice_id} not found")
            if invoice["status"] == "paid":
                return mock.error(409, "invoice already paid")
            invoice["status"] = "paid"
            return {"invoice": invoice}
        '''))

    # 5. provenance: merge the verified proposals, then upstream + stamp
    code, out = mock_cli(capsys, "scan", "shop/", "--name", "billing", "--base-url-hint",
                         "BILLING_URL", "--write")
    assert code == 0 and len(out["write"]["added"]) == 4 and out["write"]["comments_kept"]
    text = (folder / "mock.yaml").read_text()
    assert text.startswith("# Mock definition.")
    text = text.replace("description: TODO one line on what the real service does",
                        "description: Internal billing; invoices are created, then paid.")
    text = text.replace("  repo: ../billing\n  paths: []\n",
                        "  repo: ../billing-service\n  paths:\n    - path: billing/api.py\n"
                        "    - path: billing/models.py\n")
    (folder / "mock.yaml").write_text(text)
    code, out = mock_cli(capsys, "stamp", "billing")
    assert code == 0 and len(out["paths"]) == 2

    # 6. self-tests from the dependency's own tests
    (folder / "test_mock.py").write_text(textwrap.dedent('''\
        def test_create_then_pay(client):
            r = client.post("/v2/invoices", json={"customer": "c1", "amount_cents": 500})
            assert r.status_code == 201
            assert r.json() == {"invoice": {"id": "inv_1", "customer": "c1",
                                            "amount_cents": 500, "status": "open"}}
            assert client.post("/v2/invoices/inv_1/pay").json()["invoice"]["status"] == "paid"
            assert client.post("/v2/invoices/inv_1/pay").status_code == 409


        def test_unknown_invoice(client):
            r = client.get("/v2/invoices/inv_404")
            assert r.status_code == 404
            assert r.json() == {"error": "invoice inv_404 not found"}
        '''))

    # 7. check: the readiness call site is not served yet
    code, result = mock_cli(capsys, "check", "billing")
    assert code == 1
    errors = [i for i in result["mocks"][0]["issues"] if i["level"] == "error"]
    assert [e["code"] for e in errors] == ["uncovered_call"]
    assert "GET /v2/ready" in errors[0]["message"] and "stubs.yaml" in errors[0]["hint"]
    assert result["mocks"][0]["tests"]["passed"] == 2

    # 8. run the app's tests against the mock, read the unmatched call, paste the stub
    server = start_run(Path("mocks"), tmp_path / "state", "--reload", "--poll", "0.1")
    try:
        url = f"{server.url}/_/billing"
        first = app_tests(app, url)
        assert first.returncode != 0 and "billing is not ready" in first.stdout
        code, out = mock_cli(capsys, "calls", "billing", "--unmatched", "--url", server.url)
        assert code == 1
        [call] = out["calls"]
        stub = call["suggestion"]["stub"]
        assert (stub["method"], stub["path"]) == ("GET", "/v2/ready")
        stub["response"]["json"] = {"ready": True}  # what billing/api.py returns
        stubs = yaml.safe_load((folder / "stubs.yaml").read_text())
        stubs["stubs"] = [stub]
        (folder / "stubs.yaml").write_text(yaml.safe_dump(stubs, sort_keys=False))
        deadline = time.monotonic() + 10
        second = app_tests(app, url)
        while second.returncode != 0 and time.monotonic() < deadline:  # reload is polled
            time.sleep(0.1)
            second = app_tests(app, url)
        assert second.returncode == 0, second.stdout
        code, cov = mock_cli(capsys, "coverage", "--url", server.url)
        assert cov["mocks"][0]["never_exercised_call_sites"] == []
        assert cov["mocks"][0]["calls_not_in_client_calls"] == []
    finally:
        stop(server)

    # clean check: no errors, no stale upstream, every route used by a call site
    code, result = mock_cli(capsys, "check", "billing")
    assert code == 0, result
    found = {i["code"] for i in result["mocks"][0]["issues"]}
    assert not found & {"uncovered_call", "unused_route", "upstream_stale", "upstream_missing",
                        "call_site_missing"}, result
