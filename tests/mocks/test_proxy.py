from __future__ import annotations

import httpx
import pytest

from mockyard.mocks import MockHost, MocksClient


@pytest.fixture
def upstream():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"upstream": True, "path": request.url.path, "query": request.url.query.decode()},
            headers={"X-Upstream": "yes", "Set-Cookie": "sid=abc"},
        )

    return seen, httpx.MockTransport(handler)


@pytest.fixture
def env(upstream):
    seen, transport = upstream
    host = MockHost(proxy_transport=transport)
    with MocksClient(app=host) as mocks:
        yield seen, mocks
    host.close()


def test_pass_through_and_intercept_priority(env):
    seen, mocks = env
    real = mocks.proxy("github", target="https://ghe.corp.test/api/v3", host="github.corp.test")
    r = mocks.http.get("http://github.corp.test/repos/a/b?per_page=5",
                       headers={"Authorization": "token t"})
    assert r.status_code == 200 and r.json()["upstream"] is True
    assert seen[0].url == "https://ghe.corp.test/api/v3/repos/a/b?per_page=5"
    assert seen[0].headers["host"] == "ghe.corp.test"
    assert seen[0].headers["authorization"] == "token t"  # forwarded, but redacted in records
    assert r.headers["x-upstream"] == "yes"
    exp = real.intercept(method="POST", path="/repos/a/b/pulls",
                         response={"status": 422, "json": {"message": "nope"}})
    r = mocks.http.post("http://github.corp.test/repos/a/b/pulls", json={})
    assert (r.status_code, r.json()) == (422, {"message": "nope"})
    assert len(seen) == 1  # intercepted, not proxied
    exp.verify()
    records = real.requests()
    assert [(x.proxied, x.matched_by) for x in records] == [(True, "proxy"),
                                                            (False, "expectation")]
    assert records[0].headers["authorization"] == "token <redacted>"
    assert records[0].response_headers["set-cookie"] == "sid=<redacted>"
    real.assert_called(method="GET", path="/repos/a/b", times=1)
    with pytest.raises(AssertionError, match="expected 2 call"):
        real.assert_called(method="GET", path="/repos/a/b", times=2)
    mocks.verify()


def test_proxy_target_validation(env):
    _, mocks = env
    for bad in ("ftp://x", "https://user:pw@x", "https://x/?q=1", "https://x/#f", "/relative"):
        with pytest.raises(ValueError, match="proxy target"):
            mocks.proxy("bad", target=bad)


def test_unreachable_upstream_is_502():
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    host = MockHost(proxy_transport=httpx.MockTransport(fail))
    with MocksClient(app=host) as mocks:
        mocks.proxy("down", target="http://down.internal:9")
        r = mocks.http.get("http://down/x")
        assert r.status_code == 502
        assert "could not reach http://down.internal:9" in r.json()["error"]


def test_declared_proxy_in_mock_yaml(tmp_path, upstream):
    seen, transport = upstream
    folder = tmp_path / "legacy"
    folder.mkdir()
    (folder / "mock.yaml").write_text("name: legacy\nproxy: http://legacy.internal:8080/base\n")
    host = MockHost(tmp_path, proxy_transport=transport)
    with MocksClient(app=host) as mocks:
        assert mocks.http.get("http://legacy/x").json()["path"] == "/base/x"
        mocks.reset()  # declared proxy survives reset
        assert mocks.http.get("http://legacy/y").json()["path"] == "/base/y"
