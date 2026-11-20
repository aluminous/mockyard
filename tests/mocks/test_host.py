from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks.client import MocksError
from mockyard.mocks.spec import UNCLAIMED

from .conftest import SIMPLE, write_mock


def test_host_dispatch_ignores_port_and_case(mocks_dir, make_host):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"),
               config={"hostnames": ["items.corp.test"]})
    host, mocks = make_host()
    http = mocks.http
    for h in ("items", "ITEMS:8080", "items.corp.test", "Items.Corp.Test:443"):
        r = http.post("/v1/items", json={"n": 1}, headers={"Host": h})
        assert r.status_code == 201, (h, r.text)
    assert http.get("/_/items/v1/items/item-1").json() == {"id": "item-1", "n": 1}
    calls = mocks.service("items").requests()
    assert [c.host for c in calls][:2] == ["items", "items"]
    assert all(c.matched_by == "handler" for c in calls)


def test_tests_read_and_set_mock_state(mocks_dir, make_host):
    """pipelib: a test had no way to set `mock.state` (it added a PUT /__scenario route)."""
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    host, mocks = make_host()
    svc = mocks.service("items")
    assert svc.state == {"items": {}}
    svc.state = {"items": {"seeded": {"id": "seeded"}}}
    assert mocks.http.get("/_/items/v1/items/seeded").json() == {"id": "seeded"}
    assert svc.update_state(mode="slow") == {"items": {"seeded": {"id": "seeded"}},
                                             "mode": "slow"}
    mocks.reset()
    assert svc.state == {"items": {}}  # back to the initial state with the reset
    with pytest.raises(MocksError, match="has no state"):
        _ = mocks.service("nope").state


def test_isolated_imports_same_helper_module_name(mocks_dir, make_host):
    for name, value in (("alpha", "A"), ("beta", "B")):
        write_mock(
            mocks_dir, name,
            f"""
            from mockyard.mocks import Mock
            from .helpers import VALUE
            mock = Mock("{name}")

            @mock.get("/which")
            def which(request):
                return {{"value": VALUE}}
            """,
            files={"helpers.py": f"VALUE = {value!r}\n"},
        )
    _, mocks = make_host()
    assert mocks.http.get("http://alpha/which").json() == {"value": "A"}
    assert mocks.http.get("http://beta/which").json() == {"value": "B"}


def test_absolute_local_import_gets_hint(mocks_dir, make_host):
    write_mock(mocks_dir, "gamma", "import gamma_local_helpers\nfrom mockyard.mocks import Mock\n"
               "mock = Mock('gamma')\n", files={"gamma_local_helpers.py": "X = 1\n"})
    _, mocks = make_host()
    [info] = mocks.mocks()
    assert info["status"] == "error"
    assert "from .gamma_local_helpers import" in info["error"]
    r = mocks.http.get("http://gamma/anything")
    assert r.status_code == 503 and "failed to load" in r.json()["error"]


def test_unmatched_call_501_skeleton_and_stub_paste(mocks_dir, make_host, journal):
    folder = write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    host, mocks = make_host()
    r = mocks.http.post("http://items/v1/items/item-3/archive?force=1", json={"why": "old"})
    assert r.status_code == 501
    body = r.json()
    assert body["mock"] == "items" and body["method"] == "POST"
    assert body["path"] == "/v1/items/item-3/archive"
    assert "stubs.yaml" in body["hint"] and "mock.py" in body["hint"]
    [rec] = mocks.requests(unmatched_only=True)
    assert not rec.matched and rec.matched_by == "none"
    suggestion = rec.raw["suggestion"]
    assert '@mock.post("/v1/items/{item_id}/archive")' in suggestion["handler"]
    assert "observed request body" in suggestion["handler"]
    # the unmatched entity carries the same suggestion
    events = [e for e in journal.read() if e.kind == "mocks.unmatched"]
    assert events[-1].entity == f"mocks/items/unmatched/{rec.raw['n']}"
    assert events[-1].state["suggestion"]["stub"] == suggestion["stub"]
    # paste the stub into stubs.yaml, reload: the same request now matches
    (folder / "stubs.yaml").write_text("stubs:\n" + suggestion["stub_yaml"])
    assert yaml.safe_load((folder / "stubs.yaml").read_text())["stubs"][0]["path"] == (
        "/v1/items/item-3/archive"
    )
    assert host.reload("items")["result"] == "reloaded"
    r = mocks.http.post("http://items/v1/items/item-3/archive?force=1", json={"why": "old"})
    assert r.status_code == 200 and r.json() == {}
    assert mocks.service("items").requests()[-1].matched_by == "stub"


def test_unclaimed_host_recorded_under_pseudo_mock(make_host):
    _, mocks = make_host()
    r = mocks.http.get("http://nobody.corp.test/x")
    assert r.status_code == 501
    assert "no mock claims host 'nobody.corp.test'" in r.json()["error"]
    assert "mockyard mock new nobody" in r.json()["hint"]
    [rec] = mocks.requests(unmatched_only=True)
    assert rec.mock == UNCLAIMED
    try:
        mocks.verify()
    except AssertionError as exc:
        assert "nobody.corp.test/x" in str(exc)
    else:
        raise AssertionError("verify should fail on unmatched calls")


def test_stub_matchers_and_priority(mocks_dir, make_host):
    write_mock(
        mocks_dir, "items", SIMPLE.format(name="items"),
        stubs=[
            {"method": "GET", "path": "/v1/items/{item_id}",
             "response": {"json": {"from": "stub"}}},  # shadowed by the handler
            {"method": "POST", "path": "/v1/search", "headers": {"X-Tenant": "t1"},
             "json_paths": {"$.q": "a"}, "response": {"status": 202, "json": {"tenant": "t1"}}},
            {"method": "POST", "path": "/v1/search",
             "response": {"status": 200, "body": "plain", "headers": {"X-Stub": "1"}}},
        ],
    )
    _, mocks = make_host()
    assert mocks.http.get("http://items/v1/items/zz").status_code == 404  # handler wins
    r = mocks.http.post("http://items/v1/search", json={"q": "a"}, headers={"x-tenant": "t1"})
    assert (r.status_code, r.json()) == (202, {"tenant": "t1"})
    r = mocks.http.post("http://items/v1/search", json={"q": "b"}, headers={"x-tenant": "t1"})
    assert (r.status_code, r.text, r.headers["x-stub"]) == (200, "plain", "1")


def test_journal_entities_and_redaction(mocks_dir, make_host, journal):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    _, mocks = make_host(test_id=lambda: "tests/test_x.py::test_y")
    mocks.http.post(
        "http://items/v1/items",
        json={"name": "n"},
        headers={"Authorization": "Bearer s3cret", "X-Api-Key": "k", "Cookie": "a=b",
                 "X-Other": "visible"},
    )
    events = journal.read()
    status = [e for e in events if e.kind == "mocks.status"]
    assert status[0].entity == "mocks/items/status" and status[0].state["status"] == "ok"
    [call] = [e for e in events if e.kind == "mocks.call"]
    assert call.entity == "mocks/items/calls/1"
    snap = call.state
    assert snap["request"]["method"] == "POST" and snap["request"]["body"] == {"name": "n"}
    assert snap["response"]["status"] == 201 and snap["response"]["body"] == {"id": "item-1"}
    assert snap["matched_by"] == "handler" and snap["route"] == "/v1/items"
    assert snap["test"] == "tests/test_x.py::test_y"
    assert snap["duration_ms"] >= 0
    # records returned through the control API are redacted too
    rec = mocks.service("items").records()[0]
    headers = rec["request"]["headers"]
    assert headers["authorization"] == "Bearer <redacted>"  # the scheme is kept
    assert headers["x-api-key"] == "<redacted>"
    assert headers["cookie"] == "a=<redacted>"  # cookie names are kept
    assert headers["x-other"] == "visible"
    assert "s3cret" not in str(snap)


def test_handler_exception_is_500_with_location(mocks_dir, make_host):
    write_mock(mocks_dir, "boom", """
        from mockyard.mocks import Mock
        mock = Mock("boom")

        @mock.post("/x")
        async def x(request):
            body = await request.json()
            return {"v": body["missing"]}
        """)
    _, mocks = make_host()
    r = mocks.http.post("http://boom/x", json={})
    assert r.status_code == 500
    assert "KeyError" in r.json()["error"] and r.json()["at"] == "mock.py:8"


def test_faults_delay_and_status(mocks_dir, make_host):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    _, mocks = make_host()
    items = mocks.service("items")
    items.fault(status=503, path="/v1/items/{item_id}")
    r = mocks.http.get("http://items/v1/items/a")
    assert r.status_code == 503 and r.json()["error"] == "mockyard: injected fault"
    assert mocks.http.post("http://items/v1/items", json={}).status_code == 201  # other route
    rec = items.requests()[0]
    assert rec.raw["fault"]["status"] == 503 and rec.matched_by == "handler"
    items.clear_faults()
    items.fault(delay_ms=150, method="POST")
    started = time.perf_counter()
    assert mocks.http.post("http://items/v1/items", json={}).status_code == 201
    assert time.perf_counter() - started >= 0.15
    mocks.reset()  # reset clears faults: the next call is recorded without one
    assert mocks.http.get("/__mocks/faults").json() == {"faults": []}
    mocks.http.post("http://items/v1/items", json={})
    [after] = items.requests()
    assert "fault" not in after.raw and after.matched_by == "handler"


def test_hot_reload_resets_one_mock_and_survives_broken_edit(mocks_dir, make_host, journal):
    a = write_mock(mocks_dir, "alpha", SIMPLE.format(name="alpha"))
    write_mock(mocks_dir, "beta", SIMPLE.format(name="beta"))
    host, mocks = make_host()
    mocks.http.post("http://alpha/v1/items", json={})
    mocks.http.post("http://beta/v1/items", json={})
    assert host.reload("alpha")["result"] == "unchanged"
    # a real edit: new route, state of alpha starts fresh, beta keeps its state
    (a / "mock.py").write_text((a / "mock.py").read_text() + (
        '\n@mock.get("/v2/ping")\ndef ping(request):\n    return {"pong": True}\n'
    ))
    assert mocks.reload("alpha")["result"] == "reloaded"
    assert mocks.http.get("http://alpha/v2/ping").json() == {"pong": True}
    assert mocks.http.get("http://alpha/v1/items/item-1").status_code == 404
    assert mocks.http.get("http://beta/v1/items/item-1").status_code == 200
    # a broken edit: previous version keeps serving, error reported
    (a / "mock.py").write_text("from mockyard.mocks import Mock\nmock = Mock('alpha'\n")
    result = mocks.reload("alpha")
    assert result["result"] == "error" and "SyntaxError" in result["error"]
    assert result["serving"] == "previous version"
    assert mocks.http.get("http://alpha/v2/ping").json() == {"pong": True}
    info = {m["name"]: m for m in mocks.mocks()}
    assert info["alpha"]["status"] == "error" and "mock.py:2" in info["alpha"]["error"]
    last_status = [e for e in journal.read() if e.entity == "mocks/alpha/status"][-1]
    assert last_status.state["status"] == "error"
    # polling picks up the fix
    host.start_polling(0.05)
    try:
        (a / "mock.py").write_text(SIMPLE.format(name="alpha"))
        deadline = time.monotonic() + 5
        while host.entry("alpha").status != "ok" and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        host.stop_polling()
    assert host.entry("alpha").status == "ok"
    assert mocks.http.get("http://alpha/v2/ping").status_code == 501


def test_poll_discovers_new_folder(mocks_dir, make_host):
    host, mocks = make_host()
    write_mock(mocks_dir, "late", SIMPLE.format(name="late"))
    results = host.reload_all()
    assert results[0]["result"] == "loaded"
    assert mocks.http.post("http://late/v1/items", json={}).status_code == 201


def test_hostname_conflict_reported(mocks_dir, make_host):
    write_mock(mocks_dir, "alpha", SIMPLE.format(name="alpha"), config={"hostnames": ["shared"]})
    write_mock(mocks_dir, "beta", SIMPLE.format(name="beta"), config={"hostnames": ["shared"]})
    _, mocks = make_host()
    info = {m["name"]: m for m in mocks.mocks()}
    assert info["beta"]["status"] == "error" and "already claimed" in info["beta"]["error"]


def test_several_hosts_per_process(tmp_path: Path):
    for i in (1, 2):
        write_mock(tmp_path / f"d{i}", "items", SIMPLE.format(name="items"))
    h1, h2 = MockHost(tmp_path / "d1"), MockHost(tmp_path / "d2")
    with MocksClient(app=h1) as c1, MocksClient(app=h2) as c2:
        c1.http.post("http://items/v1/items", json={})
        assert len(c1.requests()) == 1 and c2.requests() == []
        assert c2.http.get("http://items/v1/items/item-1").status_code == 404


def test_example_mock_serves_through_host(make_host):
    host = MockHost()
    from .conftest import EXAMPLE_MOCKS

    host.add_folder(EXAMPLE_MOCKS / "scanner")
    with MocksClient(app=host) as mocks:
        http = mocks.http
        scan_id = http.post("http://scanner.corp.test/v1/scans",
                            json={"repository": "acme/app"}).json()["scanId"]
        assert [http.get(f"http://scanner/v1/scans/{scan_id}").json()["status"]
                for _ in range(3)] == ["queued", "running", "completed"]
        assert http.get("http://scanner/healthz").json() == {"status": "ok"}
        assert {r.matched_by for r in mocks.requests()} == {"handler", "stub"}
    host.close()


def test_publish_baseline_reemits_folder_mock_status(mocks_dir, make_host, journal):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    host, mocks = make_host()
    mocks.service("dyn").expect(path="/x")          # dynamic: not a baseline entity
    before = journal.last_seq
    host.publish_baseline()
    emitted = journal.read(before)
    assert [(e.kind, e.entity) for e in emitted] == [("mocks.status", "mocks/items/status")]
    assert emitted[0].state["status"] == "ok"
