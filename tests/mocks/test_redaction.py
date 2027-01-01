"""What is redacted where: the live control API, the journal, recordings and capture."""

from __future__ import annotations

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks.capture import capture
from mockyard.mocks.check import check_mock
from mockyard.mocks.recordings import Recording
from mockyard_emulators.core import InProcessEventSink, Journal
from mockyard_emulators.core.journal import redact_query

from .conftest import write_mock
from .test_capture import record


def test_redact_query_by_the_journal_key_rule() -> None:
    assert redact_query("") == ""
    assert redact_query("access_token=abc&page=2&client%5Fsecret=s&password=&x") == (
        "access_token=<redacted>&page=2&client%5Fsecret=<redacted>&password=&x")
    assert redact_query("next_page_token=n&token=t") == "next_page_token=n&token=<redacted>"
    assert redact_query("token=<redacted>") == "token=<redacted>"
    assert redact_query("api_key=k&apikey=k&client-api-key=k&key=plain") == (
        "api_key=<redacted>&apikey=<redacted>&client-api-key=<redacted>&key=plain")


def test_live_api_and_journal_redact_credential_headers_and_query(tmp_path) -> None:
    journal = Journal(tmp_path / "journal.jsonl")
    folder = write_mock(tmp_path / "mocks", "svc", stubs=[
        {"method": "POST", "path": "/oauth/token",
         "response": {"json": {"access_token": "tok-from-server"}}}])
    host = MockHost(folder.parent, sink=InProcessEventSink(journal, "mocks"))
    with MocksClient(app=host) as mocks:
        mocks.http.post("http://svc/oauth/token?access_token=q-s3cret&page=2",
                        headers={"X-Auth-Token": "h-s3cret", "X-Trace": "visible"},
                        json={"client_secret": "b-s3cret", "grant_type": "client_credentials"})
        [rec] = mocks.service("svc").requests()
    host.close()
    journal.close()
    assert rec.query == "access_token=<redacted>&page=2"
    assert rec.url == "http://svc/oauth/token?access_token=<redacted>&page=2"
    assert rec.headers["x-auth-token"] == "<redacted>" and rec.headers["x-trace"] == "visible"
    # bodies stay as received in the live API: tests assert on them
    assert rec.body["client_secret"] == "b-s3cret"
    assert rec.response_body == {"access_token": "tok-from-server"}
    text = (tmp_path / "journal.jsonl").read_text()
    for secret in ("q-s3cret", "h-s3cret", "b-s3cret", "tok-from-server"):
        assert secret not in text, secret


def test_recordings_redact_the_query_of_older_records() -> None:
    rec = Recording.from_call(record("GET", "/v1/x", query="api_token=raw&page=1"))
    assert rec.query == "api_token=<redacted>&page=1"


def test_capture_and_check_flag_a_match_keyed_on_a_redacted_value(tmp_path) -> None:
    folder = write_mock(tmp_path / "mocks", "svc", config={"proxy": "https://svc.internal"})
    secret = "<redacted>"  # as the journal stores a client secret
    calls = [record("POST", "/oauth/token", 200, {"r": r},
                    req_body={"client_secret": secret, "a": a, "b": b})
             for a, b, r in ((1, 1, "x"), (1, 2, "y"), (2, 1, "y"))]  # no one field decides
    calls += [record("POST", "/v1/login", 200, {"ok": True}, req_body={"client_secret": secret}),
              record("POST", "/v1/login", 401, {"ok": False}, req_body={"client_secret": ""})]
    out = capture(folder, calls, write=True, drop_proxy=True)
    assert sorted(out["keyed_on_redacted"]) == [
        "mock.py handler POST /oauth/token (keyed on the body)",
        "stubs.yaml POST /v1/login (json_paths $.client_secret)"], out["keyed_on_redacted"]
    assert any("`<redacted>`" in step for step in out["next"]), out["next"]
    report = check_mock(folder, upstream_root=tmp_path, project_root=tmp_path)
    found = [i for i in report.issues if i["code"] == "redacted_value"]
    assert {i["level"] for i in found} == {"warning"} and len(found) == 2, report.issues
