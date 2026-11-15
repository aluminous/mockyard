"""A captured mock must be a mock, not a tape: unrecorded queries and values are declined
(`mock.unhandled()`), forwarded while `proxy:` is set, listed-but-never-looked-up ids are
reported by `capture` and `check`, and generated handlers left as they are are flagged."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mockyard.mocks import Mock, MockHost, MocksClient
from mockyard.mocks.capture import capture
from mockyard.mocks.check import check_mock
from mockyard.mocks.cli import main
from mockyard.mocks.generated import GENERATED_FILE, handler_digests

from .conftest import write_mock
from .test_capture import record

PRODUCTS = [{"sku": f"{c}-{n}", "name": f"product {c}{n}", "category": cat,
             "stock": {"available": n}}
            for c, cat in (("KIT", "kitchen"), ("GAR", "garden")) for n in range(1, 6)]


def cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def page(offset: int, limit: int = 4) -> dict[str, Any]:
    more = offset + limit < len(PRODUCTS)
    return {"items": PRODUCTS[offset:offset + limit],
            "nextCursor": cursor(offset + limit) if more else None}


def catalog_calls(*, detail_extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The flows of a CLI: every list page, two products shown, one unknown product."""
    calls = [record("GET", "/v2/products", 200, page(0), query="limit=4", mock="catalog"),
             record("GET", "/v2/products", 200, page(4), query=f"limit=4&cursor={cursor(4)}",
                    mock="catalog"),
             record("GET", "/v2/products", 200, page(8), query=f"limit=4&cursor={cursor(8)}",
                    mock="catalog")]
    for p in (PRODUCTS[0], PRODUCTS[6]):
        calls.append(record("GET", f"/v2/products/{p['sku']}", 200,
                            {**p, **(detail_extra or {})}, mock="catalog"))
    calls.append(record("GET", "/v2/products/NOPE-0", 404, {"error": "not_found"},
                        mock="catalog"))
    return calls


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    return write_mock(tmp_path / "mocks", "catalog", config={"proxy": "https://svc.internal"})


def codes(report: Any) -> dict[str, str]:
    return {i["code"]: i["level"] for i in report.issues}


def strict_codes(report: Any) -> set[str]:
    return {i["code"] for i in report.issues if i["level"] in ("error", "warning")}


# --------------------------------------------------------------------------- capture says so


def test_capture_reports_listed_ids_that_were_never_looked_up(catalog):
    out = capture(catalog, catalog_calls())
    [offer] = out["generalise"]
    assert offer["template"] == "/v2/products/{product_id}" and not offer["applied"]
    cov = offer["coverage"]
    assert (cov["source"], cov["field"], cov["listed"]) == ("GET /v2/products",
                                                            "$.items[*].sku", 10)
    assert len(cov["unlooked"]) == 8 and cov["unlooked"][:2] == ["KIT-2", "KIT-3"]
    assert cov["derivable"] and cov["derived"] == []  # only with --generalise
    [note] = out["coverage_notes"]
    assert note.startswith("GET /v2/products/{product_id}: 8 of 10 sku values in GET /v2/products "
                           "responses ($.items[*].sku) were never looked up (KIT-2, KIT-3, "
                           "KIT-4, KIT-5, +4 more)")
    assert "the recorded 404 (#6)" in note and "--generalise" in note
    assert "curl <mock run URL>/_/catalog/v2/products/KIT-2" in note
    assert out["next"][0] == note


def test_generalise_answers_listed_ids_from_the_list_items_marked_derived(catalog, capsys):
    out = capture(catalog, catalog_calls(), write=True, generalise=True, drop_proxy=True)
    assert out["generalise"][0]["coverage"]["derived"][:2] == ["KIT-2", "KIT-3"]
    assert "answers them from the list items" in out["coverage_notes"][0]
    text = (catalog / "mock.py").read_text()
    assert "8 more from the GET /v2/products list items (derived, not recorded)" in text
    host = MockHost(catalog.parent)
    with MocksClient(app=host) as mocks:
        r = mocks.http.get("http://catalog/v2/products/GAR-4")
        assert r.status_code == 200 and r.json() == PRODUCTS[8]
        assert "x-mockyard-derived" not in r.headers
        assert mocks.http.get("http://catalog/v2/products/NOPE-9").status_code == 404
        records = mocks.requests()
        assert records[0].raw["derived"] == "recordings.yaml #3 $.items[0]"
        assert "derived" not in records[1].raw
    host.close()
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    assert "lookup_partial" not in codes(report)
    assert codes(report)["capture_review_left"] == "warning"  # still generated code


def test_list_items_do_not_stand_in_for_a_richer_detail(catalog):
    out = capture(catalog, catalog_calls(detail_extra={"history": [1, 2]}), generalise=True)
    cov = out["generalise"][0]["coverage"]
    assert not cov["derivable"] and cov["derived"] == []
    assert cov["derive_reason"] == "the detail has fields the list items lack: history"
    [note] = out["coverage_notes"]
    assert "so the mock is a tape" in note and "model the collection in mock.py" in note


def test_list_items_that_differ_from_the_detail_are_not_used(catalog):
    calls = catalog_calls()
    calls[3]["response"]["body"] = {**PRODUCTS[0], "name": "renamed"}
    cov = capture(catalog, calls, generalise=True)["generalise"][0]["coverage"]
    assert not cov["derivable"] and "differs from its list item in name" in cov["derive_reason"]


# ------------------------------------------------------------------------ check catches it


def test_check_strict_fails_a_lookup_that_does_not_know_listed_ids(catalog):
    capture(catalog, catalog_calls(detail_extra={"history": []}), write=True, generalise=True,
            drop_proxy=True)
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    assert report.replay["faithful"] == report.replay["recordings"] == 6  # a faithful tape
    issue = next(i for i in report.issues if i["code"] == "lookup_partial")
    assert issue["level"] == "warning"
    assert issue["message"].startswith("GET /v2/products/{product_id}: 8 of 10 sku values the "
                                       "mock's own GET /v2/products returns")
    assert "KIT-2 (404)" in issue["message"] and "one collection" in issue["hint"]


def test_check_lookup_partial_for_a_hand_written_lookup_and_a_modelled_collection(tmp_path):
    rec_file = {"recordings": [
        {"id": 1, "at": "2026-11-14T10:00:00Z", "request": {"method": "GET",
                                                            "path": "/v1/things"},
         "response": {"status": 200, "body": {"things": [{"id": "a"}, {"id": "b"}]}}},
        {"id": 2, "at": "2026-11-14T10:00:00Z", "request": {"method": "GET",
                                                            "path": "/v1/things/a"},
         "response": {"status": 200, "body": {"id": "a"}}}]}
    tape = """
        from mockyard.mocks import Mock
        mock = Mock("things")

        @mock.get("/v1/things")
        def things(request):
            return {"things": [{"id": "a"}, {"id": "b"}]}

        @mock.get("/v1/things/{thing_id}")
        def thing(request, thing_id: str):
            return {"id": "a"} if thing_id == "a" else mock.not_found()
    """
    folder = write_mock(tmp_path / "mocks", "things", tape,
                        config={"client_calls": [{"method": "GET", "path": "/v1/things",
                                                  "source": "recorded"}]},
                        files={"recordings.yaml": yaml.safe_dump(rec_file)})
    report = check_mock(folder, upstream_root=folder, project_root=folder)
    assert "1 of 2 id values" in next(i["message"] for i in report.issues
                                      if i["code"] == "lookup_partial")
    (folder / "mock.py").write_text((folder / "mock.py").read_text().replace(
        'if thing_id == "a"', 'if thing_id in ("a", "b")').replace(
        'return {"id": "a"}', 'return {"id": thing_id}'))
    report = check_mock(folder, upstream_root=folder, project_root=folder)
    assert "lookup_partial" not in codes(report)


# --------------------------------------------------------- unrecorded queries: 501, no loop


def test_unrecorded_query_gets_a_501_and_a_cursor_client_terminates(catalog, capsys):
    capture(catalog, catalog_calls(), write=True, generalise=True, drop_proxy=True)
    host = MockHost(catalog.parent)
    with MocksClient(app=host) as mocks:
        def list_all(limit: int) -> tuple[list[str], int]:
            skus, query, status = [], f"limit={limit}", 0
            for _ in range(20):  # the old fallback (first page again) looped forever here
                r = mocks.http.get(f"http://catalog/v2/products?{query}")
                status = r.status_code
                if status != 200:
                    break
                skus += [p["sku"] for p in r.json()["items"]]
                if not r.json()["nextCursor"]:
                    break
                query = f"limit={limit}&cursor={r.json()['nextCursor']}"
            else:
                raise AssertionError("the client never reached the last page")
            return skus, status

        assert list_all(4) == ([p["sku"] for p in PRODUCTS], 200)
        assert list_all(10) == ([], 501)
        r = mocks.http.get("http://catalog/v2/products?limit=10")
        body = r.json()
        assert "'limit=10' was not recorded" in body["error"]
        assert body["request_key"] == "limit=10" and "limit=4" in body["recorded"]
        assert "mock.unhandled()" in body["hint"] and body["call"].startswith("catalog-")
        [first, *_] = mocks.requests(unmatched_only=True)
        assert first.query == "limit=10" and first.raw["declined_by"] == "/v2/products"
    host.close()


# ------------------------------------------------------------- generated vs. proxy recording


def test_generated_handlers_forward_unrecorded_values_while_proxy_is_set(catalog, monkeypatch):
    capture(catalog, catalog_calls(), write=True, generalise=True)  # proxy: kept
    seen: list[str] = []

    def real(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        sku = req.url.path.rsplit("/", 1)[-1]
        product = next((p for p in PRODUCTS if p["sku"] == sku), None)
        return httpx.Response(200 if product else 404, json=product or {"error": "not_found"})

    host = MockHost(catalog.parent, proxy_transport=httpx.MockTransport(real))
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://catalog/v2/products/KIT-1").status_code == 200  # recorded
        assert mocks.http.get("http://catalog/v2/products/GAR-5").json() == PRODUCTS[9]
        assert mocks.http.get("http://catalog/v2/products?limit=2").status_code == 404
        assert seen == ["https://svc.internal/v2/products/GAR-5",
                        "https://svc.internal/v2/products?limit=2"]
        calls = [r.raw for r in mocks.requests()]
        assert [c["matched_by"] for c in calls] == ["handler", "proxy", "proxy"]
        out = capture(catalog, calls)
        assert out["recordings"]["new"] == 2 and out["answered_locally"] == []
    host.close()


HAND_WRITTEN = """
from mockyard.mocks import Mock
mock = Mock("catalog")
KNOWN = {"KIT-1": {"sku": "KIT-1"}}

@mock.get("/v2/products/{sku}")
def product(request, sku: str):
    if sku in KNOWN:
        return KNOWN[sku]
    if sku.startswith("LOCAL"):
        return {"sku": sku}
    return mock.unhandled(f"{sku} is not modelled yet")
"""


def test_hand_written_handler_opts_into_the_proxy_and_capture_names_local_answers(catalog):
    (catalog / "mock.py").write_text(HAND_WRITTEN)
    host = MockHost(catalog.parent, proxy_transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"sku": "real"})))
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://catalog/v2/products/X-9").json() == {"sku": "real"}
        assert mocks.http.get("http://catalog/v2/products/LOCAL-1").json() == {"sku": "LOCAL-1"}
        calls = [r.raw for r in mocks.requests()]
    host.close()
    assert calls[0]["declined_by"] == "/v2/products/{sku}" and calls[0]["matched_by"] == "proxy"
    out = capture(catalog, calls)
    assert out["recordings"]["new"] == 1
    assert out["answered_locally"] == [{"method": "GET", "path": "/v2/products/LOCAL-1",
                                        "query": "", "route": "/v2/products/{sku}",
                                        "status": 200, "derived": False}]
    assert any(s.startswith("1 call(s) were answered by mock.py handlers, not forwarded")
               and "mock.unhandled()" in s for s in out["next"])
    # without the proxy the declined call is a 501, recorded as unmatched
    (catalog / "mock.yaml").write_text("name: catalog\n")
    host = MockHost(catalog.parent)
    with MocksClient(app=host) as mocks:
        r = mocks.http.get("http://catalog/v2/products/X-9")
        assert r.status_code == 501 and r.json()["error"].endswith("X-9 is not modelled yet")
        assert len(mocks.requests(unmatched_only=True)) == 1
    host.close()


def test_unhandled_outside_a_host_and_with_otherwise():
    mock = Mock("svc")

    @mock.get("/a/{x}")
    def a(request, x: str):
        return mock.unhandled("nope", otherwise=({"error": "gone"}, 404)) if x == "1" else (
            mock.unhandled("no idea", known=["2"]))

    client = mock.test_client()
    r = client.get("/a/1")
    assert (r.status_code, r.json()) == (404, {"error": "gone"})
    r = client.get("/a/3")
    assert r.status_code == 501 and r.json() == {"error": "mockyard: mock 'svc': no idea",
                                                 "known": ["2"]}


def test_unhandled_falls_back_to_a_stub_before_the_proxy(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", """
        from mockyard.mocks import Mock
        mock = Mock("svc")

        @mock.get("/a/{x}")
        def a(request, x: str):
            return mock.unhandled()
    """, stubs=[{"method": "GET", "path": "/a/stubbed", "response": {"json": {"s": 1}}}])
    host = MockHost(folder.parent)
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://svc/a/stubbed").json() == {"s": 1}
        assert mocks.http.get("http://svc/a/other").status_code == 501
        assert [r.matched_by for r in mocks.requests()] == ["stub", "none"]
    host.close()


# ------------------------------------------------------------------ generated, accepted


def test_generated_digest_ignores_comments_and_notices_code_changes(catalog, capsys):
    capture(catalog, catalog_calls(), write=True, generalise=True, drop_proxy=True)
    entries = yaml.safe_load((catalog / GENERATED_FILE).read_text())["handlers"]
    assert {e["route"] for e in entries} == {"GET /v2/products", "GET /v2/products/{product_id}"}
    assert all(not e["accepted"] for e in entries)
    text = (catalog / "mock.py").read_text()
    # deleting the REVIEW comment does not make a handler reviewed
    (catalog / "mock.py").write_text(text.replace("# REVIEW:", "# reviewed (not really):"))
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    left = [i for i in report.issues if i["code"] == "capture_review_left"]
    assert len(left) == 2 and "mockyard mock accept catalog" in left[0]["hint"]
    assert codes(report)["no_self_tests"] == "info"  # generated only: not nagged twice
    # a change to the helper the lookup calls counts as a change to the lookup
    changed = text.replace("    if key in table:\n        return table[key]\n    otherwise",
                           "    if key in table:\n        return table[key]  \n    otherwise")
    assert handler_digests(changed) == handler_digests(text)  # whitespace only
    changed = text.replace("otherwise = default\n", "otherwise = default or None\n")
    assert changed != text
    assert handler_digests(changed)["GET /v2/products/{product_id}"] != handler_digests(text)[
        "GET /v2/products/{product_id}"]
    (catalog / "mock.py").write_text(changed)
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    # still answering through the generated helper with its recorded table: still a tape
    left = {i["message"].split()[2]: i["message"] for i in report.issues
            if i["code"] == "capture_review_left"}
    assert set(left) == {"/v2/products", "/v2/products/{product_id}"}
    assert "was edited, but still answers through" in left["/v2/products/{product_id}"]
    assert codes(report)["no_self_tests"] == "info"
    # a real rewrite (no recorded table) is hand-written: self-tests are expected
    text = (catalog / "mock.py").read_text()
    start = text.index('@mock.get("/v2/products/{product_id}")')
    end = text.index("\n\n\n", start) if "\n\n\n" in text[start:] else len(text)
    (catalog / "mock.py").write_text(text[:start] + (
        '@mock.get("/v2/products/{product_id}")\n'
        "def product(request, product_id: str):\n"
        "    return {'sku': product_id}\n") + text[end:])
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    assert [i["message"].split()[1:4] for i in report.issues
            if i["code"] == "capture_review_left"] == [["GET", "/v2/products", "in"]]
    assert codes(report)["no_self_tests"] == "warning"
    assert "GET /v2/products/{product_id}" in next(i["message"] for i in report.issues
                                            if i["code"] == "no_self_tests")
    # accept the rest on purpose
    capsys.readouterr()
    assert main(["accept", "catalog", "GET /v2/products", "--dir", str(catalog.parent),
                 "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["accepted"] == ["GET /v2/products"]
    report = check_mock(catalog, upstream_root=catalog, project_root=catalog)
    assert "capture_review_left" not in codes(report)
    assert main(["accept", "catalog", "GET /nope", "--dir", str(catalog.parent)]) == 2


def test_broken_generated_file_is_an_error(catalog):
    capture(catalog, catalog_calls(), write=True, generalise=True, drop_proxy=True)
    (catalog / GENERATED_FILE).write_text("handlers: [1]\n")
    assert codes(check_mock(catalog, upstream_root=catalog, project_root=catalog))[
        "generated_invalid"] == "error"
