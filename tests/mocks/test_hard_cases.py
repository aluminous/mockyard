"""Fixes from the hard-case eval passes: self-tests reach stubs, `capture_review_left` survives a
trivial edit, the write probe (`write_not_modelled`), `success_not_recorded`, redaction that
keeps the authorization scheme, and `calls --unmatched` across a host restart."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks.capture import capture
from mockyard.mocks.check import check_mock
from mockyard.mocks.cli import main
from mockyard.mocks.spec import redact_headers
from mockyard.runtime import InProcessEventSink, Journal
from mockyard.runtime.journal import REDACTED, is_redacted, redact_value

from .conftest import write_mock
from .test_capture import record


def check(folder: Path) -> Any:
    return check_mock(folder, upstream_root=folder, project_root=folder)


def codes(report: Any) -> dict[str, str]:
    return {i["code"]: i["level"] for i in report.issues}


def issue(report: Any, code: str) -> dict[str, Any]:
    return next(i for i in report.issues if i["code"] == code)


def recordings(*items: tuple) -> str:
    """``(method, path, status, response body[, request body[, headers[, query]]])``."""
    out = []
    for n, item in enumerate(items, 1):
        method, path, status, body, *rest = item
        req: dict[str, Any] = {"method": method, "path": path}
        if len(rest) > 2 and rest[2]:
            req["query"] = rest[2]
        if len(rest) > 1 and rest[1]:
            req["headers"] = rest[1]
        if rest and rest[0] is not None:
            req["body"] = rest[0]
        out.append({"id": n, "at": "2026-11-14T10:00:00Z", "request": req,
                    "response": {"status": status, "body": body,
                                 "headers": {"content-type": "application/json"}}})
    return yaml.safe_dump({"recordings": out}, sort_keys=False)


# ------------------------------------------------------------------- 1. self-tests and stubs


def test_self_tests_reach_stubs_like_the_host(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", """
        from mockyard.mocks import Mock
        mock = Mock("svc")

        @mock.get("/v1/items/{item_id}")
        def item(request, item_id: str):
            return {"id": item_id}
    """, config={"client_calls": [
        {"method": "GET", "path": "/v1/items/{item_id}", "source": "recorded"},
        {"method": "GET", "path": "/healthz", "source": "recorded"},
        {"method": "POST", "path": "/v1/items", "source": "recorded"}]},
        stubs=[{"method": "GET", "path": "/healthz", "response": {"json": {"ok": True}}},
               {"method": "POST", "path": "/v1/items",
                "response": {"status": 201, "json": {"id": "i-1"}}}],
        files={"test_mock.py": """
            def test_health(client):
                assert client.get("/healthz").json() == {"ok": True}

            def test_create_is_stubbed(client):
                r = client.post("/v1/items", json={"name": "x"})
                assert (r.status_code, r.json()) == (201, {"id": "i-1"})

            def test_handler_still_first(client):
                assert client.get("/v1/items/a").json() == {"id": "a"}

            def test_unknown_route_is_the_hosts_501(client):
                r = client.get("/nope")
                assert r.status_code == 501 and r.json()["error"].startswith("mockyard:")
        """})
    report = check(folder)
    assert report.tests == {"passed": 4, "failed": []}, report.issues


def test_a_raising_handler_is_named_in_the_failed_self_test(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", """
        from mockyard.mocks import Mock
        mock = Mock("svc")

        @mock.get("/boom")
        def boom(request):
            raise KeyError("missing")
    """, files={"test_mock.py": """
        def test_boom(client):
            assert client.get("/boom").status_code == 200
    """})
    [failed] = check(folder).tests["failed"]
    assert "the handler for GET /boom raised KeyError" in failed["error"]


def test_pytest_plugin_client_serves_stubs(tmp_path):
    from mockyard.mocks.check import self_test_client
    from mockyard.mocks.loader import load_mock

    folder = write_mock(tmp_path / "mocks", "svc", """
        from mockyard.mocks import Mock
        mock = Mock("svc")
    """, stubs=[{"method": "GET", "path": "/healthz", "response": {"json": {"ok": True}}}])
    loaded = load_mock(folder)
    try:
        client, _ = self_test_client(loaded)
        with client:
            assert client.get("/healthz").json() == {"ok": True}
    finally:
        loaded.unload()


# ------------------------------------------------- 2. capture_review_left survives an edit

PARTS = [{"id": f"prt_{n:04d}", "sku": f"SKU-{n}", "name": f"part {n}"} for n in (1, 2)]


def parts_calls() -> list[dict[str, Any]]:
    key = {"x-api-key": "<redacted>"}
    return [
        record("GET", "/api/v1/parts", 200, {"data": PARTS, "total": 2}, query="page=1",
               mock="parts", headers=key),
        record("GET", "/api/v1/parts", 200, {"data": [], "total": 2}, query="page=2",
               mock="parts", headers=key),
        *[record("GET", f"/api/v1/parts/{p['id']}", 200, p, mock="parts", headers=key)
          for p in PARTS],
        record("POST", "/api/v1/parts", 422, {"error": {"code": "validation_failed"}},
               req_body={}, mock="parts", headers=key),
        record("POST", "/api/v1/parts", 409, {"error": {"code": "sku_exists"}},
               req_body={"sku": "SKU-1", "name": "dup"}, mock="parts", headers=key),
    ]


# The evasion seen in a run: a key-presence check added in front of every generated handler.
EVASION = '''

def _has_key(request) -> bool:
    return bool(request.headers.get("x-api-key"))


def _no_key():
    return ({"error": {"code": "unauthorized"}}, 401)
'''


def evade(text: str) -> str:
    text = text.replace("# mockyard capture: generated handlers below",
                        EVASION + "\n# mockyard capture: generated handlers below")
    out = []
    for line in text.splitlines():
        out.append(line)
        if line.startswith("def get_api") or line.startswith("async def post_api"):
            out += ["    if not _has_key(request):", "        return _no_key()"]
    return "\n".join(out) + "\n"


@pytest.fixture
def parts(tmp_path: Path) -> Path:
    folder = write_mock(tmp_path / "mocks", "parts", config={"proxy": "https://svc.internal"})
    capture(folder, parts_calls(), write=True, generalise=True, drop_proxy=True)
    return folder


def test_capture_review_left_holds_through_a_header_check_edit(parts, capsys):
    report = check(parts)
    assert len([i for i in report.issues if i["code"] == "capture_review_left"]) == 3
    (parts / "mock.py").write_text(evade((parts / "mock.py").read_text()))
    report = check(parts)
    left = [i for i in report.issues if i["code"] == "capture_review_left"]
    assert len(left) == 3 and all("was edited, but still answers through" in i["message"]
                                  for i in left)
    assert codes(report)["no_self_tests"] == "info"  # generated, not hand-written
    assert main(["accept", "parts", "--dir", str(parts.parent)]) == 0
    assert "capture_review_left" not in codes(check(parts))
    # an accepted handler edited again, still replaying, needs a new accept
    text = (parts / "mock.py").read_text()
    (parts / "mock.py").write_text(text.replace("return _no_key()", "return _no_key()  # x")
                                   .replace('"unauthorized"', '"denied"'))
    assert codes(check(parts)).get("capture_review_left") == "warning"


def test_a_handler_reaching_the_helper_through_another_function_is_still_generated(parts):
    text = (parts / "mock.py").read_text().replace(
        "    return _replay(", "    return _answer(").replace(
        "# mockyard capture: generated handlers below",
        "def _answer(*args):\n    return _replay(*args)\n\n\n"
        "# mockyard capture: generated handlers below")
    (parts / "mock.py").write_text(text)
    assert "capture_review_left" in codes(check(parts))


# ------------------------------------------------------------------- 3. the write probe

CREATED = {"id": "prt_0003", "sku": "REC-1", "name": "recorded part", "supplier_id": "sup_1",
           "status": "active"}


def write_mock_with_create(tmp_path: Path, mock_py: str, *, stubs: list | None = None) -> Path:
    rec = recordings(
        ("GET", "/api/v1/parts", 200, {"data": PARTS, "total": 2}, None,
         {"x-api-key": "<redacted>"}, "page=1&per_page=5"),
        ("GET", "/api/v1/parts/prt_0001", 200, PARTS[0]),
        ("GET", "/api/v1/parts/prt_0002", 200, PARTS[1]),
        ("POST", "/api/v1/parts", 201, CREATED,
         {"sku": "REC-1", "name": "recorded part", "supplier_id": "sup_1"},
         {"x-api-key": "<redacted>", "content-type": "application/json"}),
    )
    calls = [{"method": m, "path": p, "source": "recorded"}
             for m, p in (("GET", "/api/v1/parts"), ("GET", "/api/v1/parts/{part_id}"),
                          ("POST", "/api/v1/parts"))]
    return write_mock(tmp_path / "mocks", "parts", mock_py, stubs=stubs,
                      config={"client_calls": calls}, files={"recordings.yaml": rec})


STATEFUL = """
import copy
from mockyard.mocks import Mock

PARTS = %r
mock = Mock("parts", state={"created": []})
SUPPLIERS = {"sup_1"}
PATTERN = %r


def _all():
    return PARTS + mock.state["created"]


@mock.get("/api/v1/parts")
def list_parts(request):
    page = int(request.query_params.get("page", "1"))
    items = _all() if page == 1 else []
    return {"data": [{k: p[k] for k in ("id", "sku", "name")} for p in items],
            "total": len(_all())}


@mock.get("/api/v1/parts/{part_id}")
def get_part(request, part_id: str):
    for p in _all():
        if p["id"] == part_id:
            return p
    return {"error": {"code": "part_not_found"}}, 404


@mock.post("/api/v1/parts")
async def create(request):
    import re
    body = await request.json()
    if body.get("supplier_id") not in SUPPLIERS or not re.fullmatch(PATTERN, body["sku"]):
        return {"error": {"code": "validation_failed"}}, 422
    if any(p["sku"] == body["sku"] for p in _all()):
        return {"error": {"code": "sku_exists"}}, 409
    part = {"id": "prt_%%04d" %% (len(_all()) + 1), "status": "active", **body}
    mock.state["created"].append(copy.deepcopy(part))
    return part, 201
"""


def test_write_probe_catches_a_stub_replayed_create(tmp_path):
    folder = write_mock_with_create(tmp_path, (STATEFUL % (PARTS, r".+")).replace(
        '@mock.post("/api/v1/parts")\nasync def create', "async def create"),
        stubs=[{"method": "POST", "path": "/api/v1/parts",
                "response": {"status": 201, "json": CREATED}}])
    report = check(folder)
    found = issue(report, "write_not_modelled")
    assert found["level"] == "warning"
    msg = found["message"]
    assert msg.startswith("POST /api/v1/parts (recording #4) is not a write in the mock")
    assert "a create with sku 'REC-1-probe', name 'recorded part-probe' answered sku 'REC-1'" \
        in msg and "(the recorded values)" in msg
    assert "GET /api/v1/parts?page=1&per_page=5 total $.total went 2 -> 2, not 3" in msg
    assert "supplier_id" not in msg  # references to other records are not changed


def test_write_probe_passes_a_stateful_handler(tmp_path):
    folder = write_mock_with_create(tmp_path, STATEFUL % (PARTS, r".+"))
    report = check(folder)
    assert "write_not_modelled" not in codes(report) and "write_probe_skipped" not in codes(
        report), report.issues


def test_write_probe_passes_a_seeded_duplicate_and_falls_back_to_the_recorded_body(tmp_path):
    # the seed holds the recorded part, so re-posting the recorded body is a 409; the probe's
    # changed sku is new, so it passes
    seeded = [*PARTS, {k: CREATED[k] for k in ("id", "sku", "name", "supplier_id", "status")}]
    folder = write_mock_with_create(tmp_path, STATEFUL % (seeded, r".+"))
    assert "write_not_modelled" not in codes(check(folder))
    # a sku pattern the changed value breaks: the recorded body is tried, and its 409 makes
    # the probe inconclusive (info), not a warning
    (folder / "mock.py").write_text(STATEFUL % (seeded, r"[A-Z]+-\d+"))
    report = check(folder)
    assert "write_not_modelled" not in codes(report)
    assert codes(report)["write_probe_skipped"] == "info"
    assert "got 409" in issue(report, "write_probe_skipped")["message"]
    # the same pattern without the seeded duplicate: the recorded body passes, and read-back
    # and growth are still required
    (folder / "mock.py").write_text(STATEFUL % (PARTS, r"[A-Z]+-\d+"))
    assert "write_not_modelled" not in codes(check(folder))


def test_write_probe_is_silent_without_a_recorded_2xx_create(tmp_path):
    folder = write_mock_with_create(tmp_path, STATEFUL % (PARTS, r".+"))
    text = (folder / "recordings.yaml").read_text().replace("status: 201", "status: 409")
    (folder / "recordings.yaml").write_text(text)
    assert not {"write_not_modelled", "write_probe_skipped"} & set(codes(check(folder)))


# --------------------------------------------------------- 4. success path not recorded


def test_capture_and_check_say_when_only_errors_were_recorded(tmp_path):
    folder = write_mock(tmp_path / "mocks", "parts", config={"proxy": "https://svc.internal"})
    out = capture(folder, parts_calls(), write=True, generalise=True, drop_proxy=True)
    [note] = out["success_notes"]
    assert note.startswith("POST /api/v1/parts: only error responses were recorded (409, 422); "
                           "a valid request gets a 501. Record one success through the proxy")
    assert "model it from the /api/v1/parts/{part_id} detail shape" in note
    assert note in out["next"]
    assert any(s.startswith("calls the application's flows never made are not in the "
                            "recordings: `mockyard mock scan . --name parts`") for s in out["next"])
    found = issue(check(folder), "success_not_recorded")
    assert found["level"] == "warning"
    assert found["message"] == ("POST /api/v1/parts: only error responses were recorded "
                                "(409, 422); a valid request gets a 501")
    assert "/api/v1/parts/{part_id} detail shape" in found["hint"]


def test_success_not_recorded_clears_with_a_self_tested_model(tmp_path):
    folder = write_mock(tmp_path / "mocks", "parts", """
        from mockyard.mocks import Mock
        mock = Mock("parts")

        @mock.post("/api/v1/parts")
        async def create(request):
            body = await request.json()
            if not body:
                return {"error": {"code": "validation_failed"}}, 422
            return {"id": "prt_9", **body}, 201
    """, config={"client_calls": [{"method": "POST", "path": "/api/v1/parts",
                                   "source": "recorded"}]},
        files={"recordings.yaml": recordings(
            ("POST", "/api/v1/parts", 422, {"error": {"code": "validation_failed"}}, {}))})
    found = issue(check(folder), "success_not_recorded")
    assert found["message"].endswith("no self-test shows the mock answering one with a 2xx")
    (folder / "test_mock.py").write_text(
        "def test_create(client):\n"
        "    assert client.post('/api/v1/parts', json={'sku': 'A'}).status_code == 201\n")
    assert "success_not_recorded" not in codes(check(folder))


def test_capture_does_not_suggest_scan_when_the_source_was_scanned(tmp_path):
    folder = write_mock(tmp_path / "mocks", "parts", config={
        "proxy": "https://svc.internal",
        "client_calls": [{"method": "GET", "path": "/api/v1/parts", "source": "cli.py:3"}]})
    out = capture(folder, parts_calls()[:1], write=True)
    assert not out["scan_suggested"]
    assert not any("mock scan" in s for s in out["next"])


# ----------------------------------------------------------------------- 5. redaction


@pytest.mark.parametrize(("name", "value", "redacted"), [
    ("Authorization", "Bearer abc.def", "Bearer <redacted>"),
    ("authorization", "Basic dXNlcjpwdw==", "Basic <redacted>"),
    ("Proxy-Authorization", "token t", "token <redacted>"),
    ("authorization", "abc", "<redacted>"),
    ("authorization", "Secret abc", "<redacted>"),  # not a known scheme: nothing kept
    ("cookie", "sid=1; theme=dark", "sid=<redacted>; theme=<redacted>"),
    ("set-cookie", "sid=abc; Path=/; HttpOnly", "sid=<redacted>"),
    ("x-api-key", "k", "<redacted>"),
    ("authorization", "Bearer <redacted>", "Bearer <redacted>"),  # idempotent
    ("authorization", "<redacted>", "<redacted>"),
])
def test_redaction_keeps_the_scheme_and_cookie_names(name, value, redacted):
    assert redact_value(name, value) == redacted
    assert redact_headers({name: value}) == {name: redacted}
    assert is_redacted(redacted)
    assert "abc" not in redact_value(name, value) and "dXNl" not in redact_value(name, value)


BEARER = """
from mockyard.mocks import Mock
mock = Mock("catalog")
ITEMS = [{"sku": "KIT-1"}, {"sku": "KIT-2"}]

def _authorised(request):
    return request.headers.get("authorization", "").startswith("Bearer ")

@mock.get("/v2/products")
def products(request):
    if not _authorised(request):
        return {"error": "unauthorized"}, 401
    return {"items": ITEMS}

@mock.get("/v2/products/{sku}")
def product(request, sku: str):
    if not _authorised(request):
        return {"error": "unauthorized"}, 401
    found = [i for i in ITEMS if i["sku"] == sku]
    return found[0] if found else ({"error": "not_found"}, 404)
"""


def test_lookup_partial_has_no_false_positive_for_a_mock_checking_the_bearer_scheme(tmp_path):
    calls = [record("GET", "/v2/products", 200, {"items": [{"sku": "KIT-1"}, {"sku": "KIT-2"}]},
                    mock="catalog"),
             record("GET", "/v2/products/KIT-1", 200, {"sku": "KIT-1"}, mock="catalog")]
    for c in calls:  # as the host redacts them now
        c["request"]["headers"] = redact_headers({"authorization": "Bearer tok-123",
                                                  "accept": "*/*"})
    folder = write_mock(tmp_path / "mocks", "catalog", BEARER,
                        config={"proxy": "https://svc.internal"})
    capture(folder, calls, write=True, drop_proxy=True)
    saved = yaml.safe_load((folder / "recordings.yaml").read_text())["recordings"]
    assert saved[0]["request"]["headers"]["authorization"] == "Bearer <redacted>"
    report = check(folder)
    assert report.replay["faithful"] == 2
    assert "lookup_partial" not in codes(report), report.issues
    # a recording from before the scheme was kept still loads and replays
    old = (folder / "recordings.yaml").read_text().replace("Bearer <redacted>", REDACTED)
    (folder / "recordings.yaml").write_text(old)
    report = check(folder)
    assert report.replay["recordings"] == 2 and "replay_failed" not in codes(report)


def test_the_host_journal_keeps_the_scheme(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    folder = write_mock(tmp_path / "mocks", "svc", stubs=[
        {"method": "GET", "path": "/a", "response": {"json": {}}}])
    host = MockHost(folder.parent, sink=InProcessEventSink(journal, "mocks"))
    with MocksClient(app=host) as mocks:
        mocks.http.get("http://svc/a", headers={"Authorization": "Bearer s3cret"})
    host.close()
    journal.close()
    text = (tmp_path / "journal.jsonl").read_text()
    assert "s3cret" not in text, text
    assert '"authorization":"Bearer <redacted>"' in text.replace('": "', '":"')


# ------------------------------------------------- 6. calls --unmatched after a restart


def test_calls_unmatched_reads_the_journal_after_a_restart(tmp_path, capsys):
    state = tmp_path / "mocks-local"
    state.mkdir()
    folder = write_mock(tmp_path / "mocks", "svc", stubs=[
        {"method": "GET", "path": "/a", "response": {"json": {}}}])
    journal = Journal(state / "journal.jsonl")
    host = MockHost(folder.parent, sink=InProcessEventSink(journal, "mocks"))
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://svc/missing?x=1").status_code == 501
        mocks.http.get("http://svc/a")
    host.close()
    journal.close()  # the host is gone: a restart would start with no calls in memory

    def calls(*extra: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = main(["calls", "svc", "--unmatched", "--url", "http://127.0.0.1:9",
                     "--state-dir", str(state), "--dir", str(folder.parent), "--json", *extra])
        return code, json.loads(capsys.readouterr().out)

    code, out = calls()
    assert code == 1 and out["missing"] == 1 and "journal files" in out["source"]
    [c] = out["calls"]
    assert c["request"]["path"] == "/missing" and c["from_journal"]
    assert '@mock.get("/missing")' in c["suggestion"]["handler"]
    # fixed in the folder: the stored call is answered now and no longer counts
    (folder / "stubs.yaml").write_text(yaml.safe_dump({"stubs": [
        {"method": "GET", "path": "/a", "response": {"json": {}}},
        {"method": "GET", "path": "/missing", "response": {"json": {"ok": 1}}}]}))
    code, out = calls()
    assert code == 0 and out["missing"] == 0
    assert out["calls"][0]["served_now"] == "stub /missing (200)"
    code, out = calls("--from-state", str(state))
    assert code == 0 and len(out["calls"]) == 1
    capsys.readouterr()
    assert main(["calls", "svc", "--url", "http://127.0.0.1:9", "--state-dir",
                 str(tmp_path / "none")]) == 3
