from __future__ import annotations

import time

import pytest

from mockyard.mocks.client import MocksError

from .conftest import SIMPLE, write_mock


@pytest.fixture
def env(mocks_dir, make_host):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"),
               config={"hostnames": ["items.corp.test"]})
    return make_host()


def test_expectation_overrides_handler_and_adds_json_content_type(env):
    _, mocks = env
    exp = mocks.service("items").expect(
        method="GET", path="/v1/items/a", response={"status": 201, "json": {"from": "exp"}}
    )
    r = mocks.http.get("http://items/v1/items/a?ignored=1")  # query string ignored
    assert (r.status_code, r.json()) == (201, {"from": "exp"})
    assert r.headers["content-type"] == "application/json"
    assert mocks.http.get("http://items/v1/items/b").status_code == 404  # exact path only
    assert exp.count() == 1
    exp.verify()
    [rec] = exp.requests()
    assert rec.matched_by == "expectation" and rec.expectation == exp.id
    mocks.verify()


def test_match_on_host_method_headers_json_paths_as_strings(env):
    _, mocks = env
    svc = mocks.service("items", host="items.corp.test")
    exp = svc.expect(
        method="POST",
        path="/v1/items",
        headers={"X-Tenant": "t1"},
        json_paths={"$.count": "3", "$.tags[0]": "a", "$['meta']['ok']": True},
        response={"status": 202, "body": "accepted", "headers": {"X-Exp": "1"}},
        times=None,
    )
    body = {"count": 3, "tags": ["a"], "meta": {"ok": True}}
    good = {"Host": "items.corp.test:9000", "x-tenant": "t1"}
    r = mocks.http.post("/v1/items", json=body, headers=good)
    assert (r.status_code, r.text, r.headers["x-exp"]) == (202, "accepted", "1")
    # other hostname of the same mock: falls through to the handler
    assert mocks.http.post("http://items/v1/items", json=body,
                           headers={"x-tenant": "t1"}).status_code == 201
    # wrong method, header, JSON value: no match
    assert mocks.http.put("/v1/items", json=body, headers=good).status_code == 501
    assert mocks.http.post("/v1/items", json=body,
                           headers={"Host": "items.corp.test", "x-tenant": "t2"}).status_code == 201
    assert mocks.http.post("/v1/items", json={**body, "count": 4},
                           headers=good).status_code == 201
    assert exp.count() == 1


def test_newest_expectation_wins(env):
    _, mocks = env
    svc = mocks.service("items")
    svc.expect(path="/x", response={"json": {"v": 1}}, times=None)
    svc.expect(path="/x", response={"json": {"v": 2}}, times=None)
    assert mocks.http.get("http://items/x").json() == {"v": 2}


def test_baseline_counting_and_exact_verify(env):
    _, mocks = env
    svc = mocks.service("items")
    for _ in range(2):
        mocks.http.post("http://items/v1/items", json={})  # before registration: not counted
    exp = svc.expect(method="POST", path="/v1/items", response={"status": 500}, times=1)
    assert exp.count() == 0
    mocks.http.post("http://items/v1/items", json={})
    assert exp.count() == 1
    exp.verify()
    mocks.http.post("http://items/v1/items", json={})
    with pytest.raises(AssertionError, match="expected 1 call"):
        exp.verify()
    with pytest.raises(AssertionError, match=r"exp-\d+ \(items: POST /v1/items\)"):
        mocks.verify()


def test_count_is_pattern_based_not_served_by(env):
    """A newer overlapping expectation serves the call; the older one still counts it."""
    _, mocks = env
    svc = mocks.service("items")
    broad = svc.expect(path="/y", response={"json": {"v": "broad"}}, times=2)
    svc.expect(path="/y", method="GET", response={"json": {"v": "narrow"}}, times=2)
    mocks.http.get("http://items/y")
    mocks.http.get("http://items/y")
    assert broad.count() == 2
    mocks.verify()


def test_times_zero_asserts_never_called(env):
    _, mocks = env
    exp = mocks.service("items").expect(path="/never", times=0)
    exp.verify()
    mocks.verify()
    mocks.http.get("http://items/never")
    with pytest.raises(AssertionError):
        exp.verify()


def test_wait_and_timeout(env):
    _, mocks = env
    exp = mocks.service("items").expect(method="POST", path="/v1/jobs", response={"json": {}})
    mocks.http.post("http://items/v1/jobs")
    assert len(exp.wait(calls=1, timeout=1, interval=0.01)) == 1
    mocks.http.get("http://items/unknown")
    started = time.monotonic()
    with pytest.raises(AssertionError, match="waited 0.2s for 2 call") as info:
        exp.wait(calls=2, timeout=0.2, interval=0.02)
    assert "unmatched calls: GET items/unknown" in str(info.value)
    assert time.monotonic() - started < 1


def test_unmatched_fails_global_verify_and_reset_clears(env):
    host, mocks = env
    mocks.service("items").expect(path="/ok", times=1)
    mocks.http.get("http://items/ok")
    mocks.verify()
    mocks.http.get("http://items/nope")
    with pytest.raises(AssertionError, match="unmatched call items-2: GET items/nope"):
        mocks.verify()
    mocks.http.post("http://items/v1/items", json={})
    mocks.reset()
    mocks.verify()
    assert mocks.requests() == []
    assert mocks.http.get("http://items/v1/items/item-1").status_code == 404  # state reset
    assert mocks.http.get("http://items/ok").status_code == 501  # expectation gone


def test_ad_hoc_service_without_folder(env):
    _, mocks = env
    svc = mocks.service("ledger", host="ledger.corp.test")
    svc.expect(method="GET", path="/balance", response={"json": {"balance": 1}})
    assert mocks.http.get("http://ledger.corp.test/balance").json() == {"balance": 1}
    # the expectation is bound to host ledger.corp.test; the bare name is not matched
    assert mocks.http.get("http://ledger/balance").status_code == 501
    mocks.reset()
    mocks.service("ledger").expect(method="GET", path="/balance")
    assert mocks.http.get("http://ledger/balance").status_code == 200
    assert mocks.requests()[-1].id == "ledger-3"  # numbers survive reset: entities not reused
    mocks.verify()
    mocks.reset()
    assert "ledger" not in [m["name"] for m in mocks.mocks()]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"response": {"status": 200, "jsno": {}}}, "unknown key.*'jsno'"),
        ({"response": {"json": {}, "body": "x"}}, "either 'json' or 'body'"),
        ({"response": {"status": 99}}, "integer HTTP status"),
        ({"response": {"delay_ms": -1}}, "non-negative"),
        ({"json_paths": {"$..x": 1}}, "unsupported JSON path"),
        ({"path": "/a?b=1"}, "query string"),
        ({"path": "/a/{id}"}, "exact paths only"),
        ({"method": "FETCH"}, "invalid HTTP method"),
    ],
)
def test_invalid_expectations_are_rejected(env, kwargs, message):
    _, mocks = env
    args = {"path": "/a", **kwargs}
    with pytest.raises(ValueError, match=message):
        mocks.service("items").expect(**args)


def test_expectation_delay(env):
    _, mocks = env
    mocks.service("items").expect(path="/slow", response={"delay_ms": 120, "json": {}})
    started = time.perf_counter()
    mocks.http.get("http://items/slow")
    assert time.perf_counter() - started >= 0.12


def test_expectation_entity_emitted(env, journal):
    _, mocks = env
    exp = mocks.service("items").expect(path="/e")
    [ev] = [e for e in journal.read() if e.kind == "mocks.expectation.registered"]
    assert ev.entity == f"mocks/items/expectations/{exp.id}"
    mocks.reset()
    assert [e for e in journal.read() if e.kind == "mocks.expectation.removed"][0].deleted


def test_passthrough_counts_and_leaves_the_answer_to_the_mock(env):
    _, mocks = env
    svc = mocks.service("items")
    exp = svc.expect(method="POST", path="/v1/items", json_paths={"$.name": "a"},
                     response="passthrough")
    assert exp.info["response"] == "passthrough"
    r = mocks.http.post("http://items/v1/items", json={"name": "a"})
    assert (r.status_code, r.json()) == (201, {"id": "item-1"})  # the handler's answer
    [rec] = exp.requests()
    assert (rec.matched_by, rec.expectation) == ("handler", exp.id)
    mocks.verify()
    # an older answering expectation still answers under a newer passthrough one
    svc.expect(path="/x", response={"json": {"v": 1}}, times=None)
    seen = svc.expect(path="/x", response="passthrough")
    assert mocks.http.get("http://items/x").json() == {"v": 1}
    assert seen.count() == 1
    with pytest.raises(ValueError, match='mapping or "passthrough"'):
        svc.expect(path="/x", response="pass")


def test_passthrough_with_a_fault(env):
    _, mocks = env
    svc = mocks.service("items")
    exp = svc.expect(method="POST", path="/v1/items", response="passthrough")
    svc.fault(method="POST", path="/v1/items", status=503)
    assert mocks.http.post("http://items/v1/items", json={}).status_code == 503
    assert exp.count() == 1
    mocks.verify()


def test_passthrough_times_zero_reports_without_hijacking(env):
    _, mocks = env
    exp = mocks.service("items").expect(method="POST", path="/v1/items", times=0,
                                        response="passthrough")
    r = mocks.http.post("http://items/v1/items", json={"name": "a"})
    assert (r.status_code, r.json()) == (201, {"id": "item-1"})
    with pytest.raises(AssertionError, match=rf"{exp.id} .* expected 0 call\(s\), got 1"):
        mocks.verify()


def test_delete_one_expectation(env):
    _, mocks = env
    svc = mocks.service("items")
    gone = svc.expect(path="/v1/items/a", response={"json": {"from": "exp"}}, times=3)
    kept = svc.expect(path="/never", times=0)
    assert mocks.http.delete(f"/__mocks/expectations/{gone.id}").status_code == 204
    assert mocks.http.get("http://items/v1/items/a").status_code == 404  # the handler again
    listed = mocks.http.get("/__mocks/expectations").json()["expectations"]
    assert [e["id"] for e in listed] == [kept.id]
    assert mocks.http.delete(f"/__mocks/expectations/{gone.id}").status_code == 404
    kept.delete()
    with pytest.raises(MocksError, match="404"):
        kept.delete()
    mocks.verify()


def test_verify_names_the_near_miss_for_a_json_path(env):
    _, mocks = env
    mocks.service("items").expect(method="POST", path="/v1/items",
                                  json_paths={"$.dedup_key": "acme/shop#1", "$.n": 1},
                                  response="passthrough")
    mocks.http.post("http://items/v1/items", json={"dedupe_key": "acme/shop#1", "n": 2})
    mocks.http.post("http://items/v1/items", json={"dedupe_key": "acme/shop#1", "n": 1})
    mocks.http.get("http://items/v1/items/item-1")  # other method: not a near miss
    [failure] = mocks.http.post("/__mocks/verify").json()["failures"]
    assert failure.endswith('expected 1 call(s), got 0; near miss items-2 (seq 2): '
                            '$.dedup_key: expected "acme/shop#1", missing')
    with pytest.raises(AssertionError, match="near miss items-2"):
        mocks.verify()


def test_near_miss_keeps_credential_headers_redacted(env):
    _, mocks = env
    mocks.service("items").expect(
        method="POST", path="/v1/items", response="passthrough",
        headers={"Authorization": "Bearer right-token", "X-Tenant": "t1"},
        json_paths={"$.password": "hunter22"})
    mocks.http.post("http://items/v1/items", json={"password": "wrong-pass"},
                    headers={"Authorization": "Bearer wrong-token", "X-Tenant": "t2"})
    [failure] = mocks.http.post("/__mocks/verify").json()["failures"]
    assert failure.endswith('near miss items-1 (seq 1): header authorization: differs; '
                            'header x-tenant: expected "t1", got "t2"; $.password: differs')
    for secret in ("right-token", "wrong-token", "hunter22", "wrong-pass"):
        assert secret not in failure
