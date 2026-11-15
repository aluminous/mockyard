from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks.capture import capture
from mockyard.mocks.check import check_mock
from mockyard.mocks.cli import main
from mockyard.mocks.recordings import Recording, Recordings, compare, load_recordings

from .conftest import write_mock
from .test_cli import start_run, stop


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def record(method: str, path: str, status: int = 200, body: Any = None, *, query: str = "",
           req_body: Any = None, matched_by: str = "proxy", mock: str = "svc",
           route: str | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """A host call record as `GET /__mocks/calls` returns it."""
    return {
        "id": f"{mock}-1", "mock": mock, "matched_by": matched_by, "route": route,
        "at": "2026-11-14T10:00:00Z", "target": "https://svc.internal",
        "request": {"method": method, "path": path, "query": query, "body": req_body,
                    "headers": {"accept": "*/*", "user-agent": "x", **(headers or {})}},
        "response": {"status": status, "body": body,
                     "headers": {"content-type": "application/json", "date": "today"}},
    }


def codes_of(issues: list[dict]) -> dict[str, str]:
    return {i["code"]: i["level"] for i in issues}


@pytest.fixture
def svc(tmp_path: Path) -> Path:
    return write_mock(tmp_path / "mocks", "svc", config={"proxy": "https://svc.internal"})


# ------------------------------------------------------------------------------ recordings


def test_recording_from_call_keeps_selected_headers_and_round_trips(tmp_path):
    rec = Recording.from_call(record("POST", "/v1/x", 201, {"id": "a"}, req_body={"k": 1},
                                     headers={"authorization": "<redacted>",
                                              "content-type": "application/json",
                                              "x-trace": "t"}))
    assert rec.request_headers == {"accept": "*/*", "authorization": "<redacted>",
                                   "content-type": "application/json"}
    assert rec.response_headers == {"content-type": "application/json"}
    assert rec.base_url == "https://svc.internal" and rec.at == "2026-11-14T10:00:00Z"
    recs = Recordings()
    assert [r.id for r in recs.merge([rec, Recording.from_call(record("POST", "/v1/x", 201,
                                                                      {"id": "a"},
                                                                      req_body={"k": 1}))])] == [1]
    (tmp_path / "recordings.yaml").write_text(recs.dump("svc"))
    text = (tmp_path / "recordings.yaml").read_text()
    assert text.startswith("# Real responses recorded") and "bodies are NOT" in text
    loaded = load_recordings(tmp_path)
    assert loaded is not None and loaded.items[0].to_dict() == rec.to_dict()
    assert recs.dump("svc") == loaded.dump("svc")  # stable formatting


def test_invalid_recordings_are_named(tmp_path):
    (tmp_path / "recordings.yaml").write_text("recordings:\n  - {id: 1, request: {}}\n")
    with pytest.raises(ValueError, match=r"recordings\[0\].request needs method and path"):
        load_recordings(tmp_path)
    (tmp_path / "recordings.yaml").write_text("ignore: [createdAt]\nrecordings: []\n")
    with pytest.raises(ValueError, match="must be a JSON path"):
        load_recordings(tmp_path)


@pytest.mark.parametrize(("recorded", "actual", "expected"), [
    ({"a": 1}, {"a": 1}, []),
    ({"a": 1, "b": 2}, {"a": 1}, [("error", "replay_missing_field", "$.b")]),
    ({"a": 1}, {"a": 1, "c": 3}, [("warning", "replay_extra_field", "$.c")]),
    ({"a": 1}, {"a": "1"}, [("error", "replay_type", "$.a")]),
    ({"a": None}, {"a": "x"}, [("warning", "replay_type", "$.a")]),
    ({"a": [1, 2]}, {"a": [1]}, [("warning", "replay_length", "$.a")]),
    ({"status": "done"}, {"status": "queued"}, [("warning", "replay_value", "$.status")]),
    ({"id": "x1"}, {"id": "y2"}, [("info", "replay_volatile", "$.id")]),
    ({"createdAt": "a"}, {"createdAt": "b"}, [("info", "replay_volatile", "$.createdAt")]),
    ({"ref": "2024-01-01T00:00:00Z"}, {"ref": "2025-01-01T00:00:00Z"},
     [("info", "replay_volatile", "$.ref")]),
    ({"n": 1.0}, {"n": 1}, []),
    ({"a-b": {"c": 1}}, {"a-b": {"c": 2}}, [("warning", "replay_value", '$["a-b"].c')]),
])
def test_compare_rules(recorded, actual, expected):
    got = [(d.level, d.code, d.where) for d in compare(recorded, actual, [])]
    assert got == expected


def test_compare_ignore_patterns_and_id_mapping():
    from mockyard.mocks.recordings import _ignore_regex

    ignore = [_ignore_regex("$.items[*].at", "t"), _ignore_regex("$.meta", "t")]
    mapping: dict[str, str] = {}
    diffs = compare({"items": [{"at": 1, "id": "ord_7"}], "meta": {"x": 1}},
                    {"items": [{"at": 2, "id": "ord-1"}], "meta": "gone"}, ignore, mapping)
    assert [(d.code, d.where) for d in diffs] == [("replay_volatile", "$.items[0].id")]
    assert mapping == {"ord_7": "ord-1"}


# ------------------------------------------------------------------------------ capture


def test_capture_proposes_without_writing(svc):
    calls = [record("GET", "/healthz", 200, {"ok": True}),
             record("GET", "/x", 200, {"ok": True}, mock="other")]
    out = capture(svc, calls)
    assert out["ok"] and out["recordings"]["new"] == 1 and "write" not in out
    assert [s["path"] for s in out["stubs"]] == ["/healthz"]
    assert not (svc / "recordings.yaml").exists() and not (svc / "stubs.yaml").exists()
    assert out["next"] == ["review the proposal, then `mockyard mock capture svc --write`"]


def test_capture_nothing_recorded_is_exit_1(svc, capsys, tmp_path):
    empty = tmp_path / "calls.json"
    empty.write_text("[]")
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--calls-file",
                    str(empty))
    assert code == 1 and "drive its flows" in out["error"]


def test_capture_body_dependent_responses_become_json_path_stubs(svc):
    calls = [record("POST", "/v1/quote", 200, {"price": p}, req_body={"kind": k, "qty": 1})
             for k, p in (("basic", 10), ("pro", 25), ("basic", 10))]
    out = capture(svc, calls, write=True)
    assert out["handlers"] == []
    assert [(s["kind"], s["review"]) for s in out["stubs"]] == [("json_paths", True)] * 2
    stubs = yaml.safe_load((svc / "stubs.yaml").read_text())["stubs"]
    assert [s["json_paths"] for s in stubs] == [{"$.kind": "basic"}, {"$.kind": "pro"}]
    report = check_mock(svc, upstream_root=svc, project_root=svc)
    assert report.replay == {"recordings": 2, "faithful": 2, "different": 0, "unserved": 0}


def test_capture_query_and_state_need_handlers(svc):
    calls = [record("GET", "/search", 200, {"hits": [q]}, query=f"q={q}") for q in "ab"]
    calls += [record("GET", "/count", 200, {"n": n}) for n in (1, 2, 3)]
    calls += [record("POST", "/echo", 200, {"got": b}, req_body={"a": b, "b": b}) for b in "xy"]
    calls += [record("POST", "/echo", 200, {"got": "z"}, req_body={"a": "x", "b": "y"})]
    out = capture(svc, calls, write=True)
    by_path = {h["path"]: h for h in out["handlers"]}
    assert by_path["/search"]["key"] == "query"
    assert by_path["/count"]["key"] == "none" and "state changed" in by_path["/count"]["reason"]
    assert by_path["/echo"]["key"] == "body"  # no single field decides it
    mock_py = (svc / "mock.py").read_text()
    assert "# mockyard capture: generated handlers below" in mock_py
    assert "async def post_echo(request):" in mock_py
    report = check_mock(svc, upstream_root=svc, project_root=svc)
    assert report.ok, report.issues
    assert report.replay == {"recordings": 8, "faithful": 8, "different": 0, "unserved": 0}

    # a second capture appends to the generated mock.py
    out = capture(svc, [record("GET", "/other", 200, {"n": n}) for n in (1, 2)], write=True)
    assert "mock.py" in out["write"]["files"]
    assert "def get_other(request):" in (svc / "mock.py").read_text()


def test_capture_leaves_a_hand_written_mock_py_alone(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", "from mockyard.mocks import Mock\n"
                        "mock = Mock('svc')\n", config={"proxy": "https://svc.internal"})
    out = capture(folder, [record("GET", "/count", 200, {"n": n}) for n in (1, 2)], write=True)
    assert out["write"]["handlers_written"] is False
    assert any("paste the handlers" in step for step in out["next"])
    assert "_replay" not in (folder / "mock.py").read_text()


def test_capture_skips_served_calls_and_keeps_existing_client_calls(tmp_path):
    folder = write_mock(
        tmp_path / "mocks", "svc", config={
            "proxy": "https://svc.internal",
            "client_calls": [{"method": "GET", "path": "/healthz", "source": "app/c.py:3"}]},
        stubs=[{"method": "GET", "path": "/healthz", "response": {"json": {"ok": True}}}])
    out = capture(folder, [record("GET", "/healthz", 200, {"ok": True}, matched_by="stub",
                                  route="/healthz"),
                           record("GET", "/v1/a/5", 200, {"id": 5}),
                           record("GET", "/v1/a/5", 200, {"id": 5})], write=True)
    assert out["recordings"] == {"file": str(folder / "recordings.yaml"), "new": 1, "total": 1}
    assert [c["path"] for c in out["client_calls"]] == ["/v1/a/{a_id}"]
    config = yaml.safe_load((folder / "mock.yaml").read_text())
    assert [c["source"] for c in config["client_calls"]] == ["app/c.py:3", "recorded"]
    again = capture(folder, [record("GET", "/v1/a/5", 200, {"id": 5})])
    assert again["stubs"] == [] and again["already_served"] == ["GET /v1/a/5 (stub)"]


def test_capture_generalise_offer_and_drop_proxy(svc, capsys, tmp_path):
    calls = [record("GET", f"/v1/users/{n}", 200, {"id": n, "name": f"u{n}"}) for n in (1, 2)]
    calls_file = tmp_path / "calls.json"
    calls_file.write_text(json.dumps({"calls": calls}))
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--calls-file",
                    str(calls_file))
    assert code == 0
    assert out["generalise"] == [{
        "method": "GET", "template": "/v1/users/{user_id}", "param": "user_id",
        "paths": ["/v1/users/1", "/v1/users/2"],
        "evidence": ["2 successful responses with the same JSON shape", "the segment is id-like",
                     "the segment is echoed in the response at $.id"],
        "fallback": None, "fallback_status": None, "applied": False, "shadowed_stubs": [],
        "coverage": None}]
    assert [s["path"] for s in out["stubs"]] == ["/v1/users/1", "/v1/users/2"]
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--calls-file",
                    str(calls_file), "--write", "--generalise", "--drop-proxy")
    assert code == 0 and out["write"]["proxy_removed"] and out["stubs"] == []
    assert [h["path"] for h in out["handlers"]] == ["/v1/users/{user_id}"]
    assert "proxy" not in yaml.safe_load((svc / "mock.yaml").read_text())
    report = check_mock(svc, upstream_root=svc, project_root=svc)
    assert report.replay["faithful"] == 2, report.issues
    host = MockHost(svc.parent)
    with MocksClient(app=host) as mocks:  # no error was recorded: other ids get a 501
        r = mocks.http.get("http://svc/v1/users/3")
        assert r.status_code == 501 and "'3' was not recorded" in r.json()["error"]
        assert r.json()["recorded"] == ["1", "2"]
        [unmatched] = mocks.requests(unmatched_only=True)
        assert unmatched.path == "/v1/users/3"
        assert mocks.http.get("http://svc/v1/users/2").json() == {"id": 2, "name": "u2"}
    host.close()


def families(calls: list[dict], tmp_path: Path) -> dict:
    folder = write_mock(tmp_path / "mocks", "svc", config={"proxy": "https://svc.internal"})
    return capture(folder, calls)


def test_name_keyed_family_needs_evidence(tmp_path):
    # two names, same shape, not echoed: declined with the reason
    out = families([record("GET", f"/v1/apps/{n}", 200, {"tier": 1}) for n in ("a1x", "zeta")],
                   tmp_path / "1")
    assert out["generalise"] == []
    [d] = out["generalise_declined"]
    assert d["template"] == "/v1/apps/{app}" and "not echoed" in d["reason"]
    # three of them are enough
    out = families([record("GET", f"/v1/apps/{n}", 200, {"tier": 1})
                    for n in ("alpha", "beta", "gamma")], tmp_path / "2")
    assert [o["template"] for o in out["generalise"]] == ["/v1/apps/{app}"]
    # echoed in a nested field: the parameter is named after it
    out = families([record("GET", f"/v1/apps/{n}", 200, {"app": {"slug": n}})
                    for n in ("alpha", "beta")], tmp_path / "3")
    assert out["generalise"][0]["template"] == "/v1/apps/{slug}"


def test_different_shapes_are_declined(tmp_path):
    out = families([record("GET", "/v1/applications/payments", 200, {"name": "payments"}),
                    record("GET", "/v1/applications/search", 200, {"hits": [], "total": 0})],
                   tmp_path)
    assert out["generalise"] == []
    [d] = out["generalise_declined"]
    assert "different JSON shapes (payments: object with name; search: object with hits, " \
        "total)" in d["reason"]
    assert [c["path"] for c in out["client_calls"]] == [
        "/v1/applications/payments", "/v1/applications/search"]


def test_first_and_version_segments_never_vary(tmp_path):
    out = families([record("GET", "/healthz", 200, {"ok": True}),
                    record("GET", "/readyz", 200, {"ok": True}),
                    record("GET", "/v1/things", 200, {"ok": True}),
                    record("GET", "/v2/things", 200, {"ok": True})], tmp_path)
    assert out["generalise"] == [] and out["generalise_declined"] == []


def test_a_single_success_with_errors_is_declined(tmp_path):
    out = families([record("GET", "/v1/apps/payments", 200, {"name": "payments"}),
                    record("GET", "/v1/apps/ghost", 404, {"error": "nope"})], tmp_path)
    [d] = out["generalise_declined"]
    assert "only 1 successful response" in d["reason"]


def test_helpers_of_an_older_generated_mock_py_are_upgraded(svc):
    from mockyard.mocks.capture import _OLD_REPLAY, GENERATED_MARKER, LOOKUP_HELPER, MOCK_PY

    older = MOCK_PY.format(name="svc", marker=GENERATED_MARKER, lookup="")
    start, end = older.index("def _replay("), older.index("    seen = mock.state")
    (svc / "mock.py").write_text(older[:start] + _OLD_REPLAY + older[end:])
    calls = [record("GET", f"/v1/users/{n}", 200, {"id": n}) for n in (1, 2)]
    capture(svc, calls, write=True, generalise=True)
    text = (svc / "mock.py").read_text()
    assert text.count("def _lookup_recorded(") == 1 and LOOKUP_HELPER.strip() in text
    assert _OLD_REPLAY not in text and "next(iter(table.values()))" not in text
    assert check_mock(svc, upstream_root=svc, project_root=svc).ok


# ------------------------------------------------------------------------------ files


def _event(rec: dict, seq: int) -> str:
    return json.dumps({"seq": seq, "kind": "mocks.call", "entity": f"mocks/{rec['mock']}/calls/"
                       f"{seq}", "state": rec})


def test_calls_from_state_reads_journal_history_and_bodies(tmp_path, svc, capsys):
    from mockyard.mocks.capture import calls_from_state

    run_dir = tmp_path / "mocks-local"
    (run_dir / "state" / "history" / "epoch-1").mkdir(parents=True)
    (run_dir / "state" / "bodies").mkdir()
    (run_dir / "state" / "bodies" / "abc").write_text('{"big": true}')
    first = {**record("GET", "/a", 200, {"n": 1}), "at": "2026-11-14T10:00:00Z"}
    second = {**record("GET", "/b", 200, {"body_ref": "bodies/abc", "bytes": 13}),
              "at": "2026-11-14T10:00:01Z"}
    other = record("GET", "/c", 200, {}, mock="other")
    (run_dir / "journal.jsonl").write_text(_event(first, 1) + "\n" + _event(other, 2) + "\n"
                                           + '{"kind": "mocks.status"}\nnot json\n')
    (run_dir / "state" / "history" / "epoch-1" / "events.jsonl").write_text(_event(first, 1))
    (run_dir / "state" / "events.jsonl").write_text(_event(second, 3) + "\n")
    calls = calls_from_state(run_dir, "svc")
    assert [c["request"]["path"] for c in calls] == ["/a", "/b"]
    assert calls[1]["response"]["body"] == {"big": True}
    assert [c["request"]["path"] for c in calls_from_state(run_dir / "journal.jsonl", "svc")] \
        == ["/a"]
    with pytest.raises(ValueError, match="no journal.jsonl or events.jsonl"):
        calls_from_state(tmp_path / "mocks", "svc")

    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--from-state",
                    str(run_dir))
    assert code == 0 and out["proxied"] == 2
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--from-state",
                    str(run_dir), "--calls-file", "x.json")
    assert code == 2 and "not both" in out["error"]
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--from-state",
                    str(tmp_path / "nope"))
    assert code == 2 and "does not exist" in out["error"]


# ------------------------------------------------------------------------------ check


def test_recorded_client_calls_need_no_source_file_and_count_as_provenance(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", config={"client_calls": [
        {"method": "GET", "path": "/healthz", "source": "recorded"}]},
        stubs=[{"method": "GET", "path": "/healthz", "response": {"json": {"ok": True}}}])
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert codes_of(report.issues) == {"no_provenance": "warning"}
    recs = Recordings()
    recs.merge([Recording.from_call(record("GET", "/healthz", 200, {"ok": True}))])
    (folder / "recordings.yaml").write_text(recs.dump("svc"))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert report.issues == [] and report.replay["faithful"] == 1


def test_old_recordings_are_info(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc",
                        stubs=[{"method": "GET", "path": "/h", "response": {"json": {}}}])
    old = (datetime.now(UTC) - timedelta(days=200)).isoformat(timespec="seconds")
    rec = Recording.from_call({**record("GET", "/h", 200, {}), "at": old})
    (folder / "recordings.yaml").write_text(Recordings([rec]).dump("svc"))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert codes_of(report.issues)["recordings_old"] == "info"


def test_unserved_recordings_with_and_without_proxy(tmp_path):
    folder = write_mock(tmp_path / "mocks", "svc", config={"proxy": "https://svc.internal"})
    rec = Recording.from_call(record("GET", "/gone", 200, {"a": 1}))
    rec.id = 1
    (folder / "recordings.yaml").write_text(Recordings([rec]).dump("svc"))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert codes_of(report.issues)["replay_unserved"] == "warning"
    (folder / "mock.yaml").write_text("name: svc\n")
    (folder / "stubs.yaml").write_text(yaml.safe_dump({"stubs": [
        {"method": "GET", "path": "/other", "response": {"json": {}}}]}))
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    assert codes_of(report.issues)["replay_unserved"] == "error"
    assert "#1 GET /gone" in next(i for i in report.issues
                                  if i["code"] == "replay_unserved")["message"]


def test_new_proxy_scaffold_passes_check_and_rejects_bad_urls(tmp_path, capsys):
    d = tmp_path / "mocks"
    code, out = run(capsys, "new", "svc", "--dir", str(d), "--proxy", "ftp://x")
    assert code == 2 and "http:// or https://" in out["error"]
    code, out = run(capsys, "new", "svc", "--dir", str(d), "--proxy", "http://svc.internal:8080")
    assert code == 0
    code, result = run(capsys, "check", "--dir", str(d))
    assert code == 0 and result["ok"]
    assert codes_of(result["mocks"][0]["issues"]) == {
        "proxy_enabled": "warning", "no_client_calls": "warning", "no_provenance": "warning"}


# ------------------------------------------------------------------------------ real host


class _Upstream(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"path": self.path, "id": 42}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


def test_capture_from_a_running_host_over_http(tmp_path, capsys):
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    mocks = tmp_path / "mocks"
    base = f"http://127.0.0.1:{upstream.server_address[1]}/base"
    assert main(["new", "svc", "--dir", str(mocks), "--proxy", base]) == 0
    server = start_run(mocks, tmp_path / "state")
    try:
        r = httpx.get(f"{server.url}/_/svc/v1/things/7")
        assert r.json() == {"path": "/base/v1/things/7", "id": 42}
    finally:
        stop(server)
    # the host is gone; its state dir still has the calls
    try:
        r = httpx.get(f"{server.url}/__mocks/healthz", timeout=0.5)
        raise AssertionError("host still running")
    except httpx.HTTPError:
        pass
    code, out = run(capsys, "capture", "svc", "--dir", str(mocks), "--url", server.url)
    assert code == 3
    server = start_run(mocks, tmp_path / "state")  # restarted: the in-memory calls are gone
    try:
        code, out = run(capsys, "capture", "svc", "--dir", str(mocks), "--url", server.url)
        assert code == 1 and "drive its flows" in out["error"]
        code, out = run(capsys, "capture", "svc", "--dir", str(mocks), "--from-state",
                        str(tmp_path / "state"), "--write")
        assert code == 0 and out["proxied"] == 1
    finally:
        stop(server)
        upstream.shutdown()
    [rec] = load_recordings(mocks / "svc").items
    assert (rec.base_url, rec.path, rec.status) == (base, "/v1/things/7", 200)
    host = MockHost(mocks)  # the captured stub answers without the upstream
    with MocksClient(app=host) as client:
        assert client.http.get("http://svc/v1/things/7").json()["id"] == 42
    host.close()


def test_auth_failures_get_a_note_not_a_guess(svc, capsys, tmp_path):
    calls = [record("GET", "/v1/items", 200, [{"id": "a"}]),
             record("GET", "/v1/secret", 401, {"error": "missing token"})]
    calls_file = tmp_path / "calls.json"
    calls_file.write_text(json.dumps(calls))
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--calls-file",
                    str(calls_file))
    assert code == 0
    assert out["auth_failures"] == [{"id": 2, "method": "GET", "path": "/v1/secret",
                                     "status": 401}]
    assert any("delete recording #2 from recordings.yaml" in s for s in out["next"])
    assert {s["path"] for s in out["stubs"]} == {"/v1/items", "/v1/secret"}  # kept: no guess
    code, out = run(capsys, "capture", "svc", "--dir", str(svc.parent), "--calls-file",
                    str(calls_file), "--write")
    assert any("authentication failure (401)" in s for s in out["next"])
