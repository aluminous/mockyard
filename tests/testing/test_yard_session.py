"""Yard/YardSession: mock verification window, session-scoped Spinnaker facade, proxy settings."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from mockyard.mocks import MocksClient
from mockyard.mocks.host import MockHost
from mockyard.testing.backend import Endpoints
from mockyard.testing.facades import App
from mockyard.testing.yard import Yard, YardSession


def test_call_during_reset_quiet_period_is_not_verified_against_the_next_test(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A call the application makes after control's reset (a late notification it reacts to in
    the quiet period) gets 501 in the new epoch; it must not fail the next test's verify."""
    from mockyard.testing import jenkins

    host = MockHost(None)
    mocks = MocksClient(app=host)
    resets = 0

    def app_handler(request: httpx.Request) -> httpx.Response:
        nonlocal resets
        resets += 1
        if resets == 1:  # the old epoch's expectations are gone: unmatched
            assert mocks.http.post("/_/scanner/v1/late").status_code == 501
        return httpx.Response(200, json={"reset": True})

    app = App("http://127.0.0.1:1", reset_path="/admin/reset", reset_quiet=0.01)
    app.http = httpx.Client(base_url=app.url, transport=httpx.MockTransport(app_handler))

    class Session:
        def __init__(self) -> None:
            self.app, self.mocks = app, mocks

        def reset(self) -> dict:
            host.reset()
            return {"epoch": 2, "bump_seq": 1}

        def has(self, component: str) -> bool:
            return component == "mocks"

    monkeypatch.setattr(jenkins, "reset", lambda y: None)
    try:
        mocks.http.get("/_/scanner/v1/before")  # the previous test's unmatched call
        y = Yard(Session(), "t::next")  # type: ignore[arg-type]
        y.reset()
        assert resets == 2 and y.mocks_after > 0
        y.verify_mocks()  # the late call is not this test's
        assert mocks.http.get("/_/scanner/v1/during").status_code == 501
        with pytest.raises(AssertionError) as ei:
            y.verify_mocks()
        assert "/v1/during" in str(ei.value) and "/v1/late" not in str(ei.value)
    finally:
        mocks.close()
        app.close()


def test_spinnaker_facade_is_shared_by_the_session_and_closed_with_it() -> None:
    ep = Endpoints(control="http://127.0.0.1:1", components={"spinnaker": "http://127.0.0.1:2"})
    session = YardSession(ep)
    first, second = Yard(session, "t::a"), Yard(session, "t::b")
    spin = first.spinnaker
    assert second.spinnaker is spin and session.spinnaker is spin
    session.close()
    assert spin.gate.is_closed


@pytest.mark.parametrize("clusters", [{}, {"hub": object()}])
def test_spinnaker_facade_maps_the_ghes_url(monkeypatch: pytest.MonkeyPatch,
                                            clusters: dict[str, Any]) -> None:
    """shipit F5: a reference built from ``yard.github.url`` must reach GHES from the
    emulator: locally that URL is GHES (``ghes`` = it), with the cluster backend it is this
    machine's forward (mapped to the Pod's GHES)."""
    from mockyard.testing.facades import Spinnaker

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(Spinnaker, "map_hosts", lambda self, hosts: sent.append(hosts) or {})
    ep = Endpoints(control="http://127.0.0.1:1", clusters=clusters,
                   components={"spinnaker": "http://127.0.0.1:2",
                               "ghes": "http://127.0.0.1:54688"})
    session = YardSession(ep)
    Yard(session, "t::a").spinnaker  # noqa: B018
    session.close()
    assert sent == [{"127.0.0.1:54688": "ghes"} if clusters else
                    {"ghes": "http://127.0.0.1:54688"}]


@pytest.fixture
def local_server() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"calls": [{"seq": 4}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_session_clients_ignore_proxy_for_loopback(local_server: str,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # discard port: nothing answers
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    ep = Endpoints(control=local_server,
                   components={"mocks": local_server, "spinnaker": local_server},
                   info={"app": {"url": local_server}})
    session = YardSession(ep)
    try:
        assert session.mocks.last_seq() == 4  # a real call through the dead proxy would fail
        assert session.control.get("/").status_code == 200
        assert session.spinnaker.gate.get("/").status_code == 200
        assert session.app is not None and session.app.get("/").status_code == 200
    finally:
        session.close()
    remote = App("https://app.example.com")
    assert remote.http.trust_env is True
    remote.close()
