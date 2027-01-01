"""Loopback URLs skip the proxy variables (core/http.py and its call sites)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mockyard.core.portforward import PortForward
from mockyard_emulators.core.http import loopback, trust_env


@pytest.mark.parametrize("url, expected", [
    ("http://127.0.0.1:7300/x", True),
    ("http://127.1.2.3", True),
    ("http://[::1]:80/", True),
    ("http://localhost:8080", True),
    ("http://LOCALHOST", True),
    ("http://app.localhost/", True),
    ("http://10.0.0.1:7300", False),
    ("https://mockyard.example.com/__admin", False),
    ("http://localhost.example.com", False),
    ("not a url", False),
])
def test_loopback(url: str, expected: bool) -> None:
    assert loopback(url) is expected
    assert trust_env(url) is (not expected)


@pytest.fixture
def local_server() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"ok": true, "components": []}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.do_GET()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def dead_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # discard port: nothing answers
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def test_port_forward_health_ignores_proxy(local_server: str, dead_proxy: None,
                                           tmp_path: Path) -> None:
    fwd = PortForward(tmp_path / "kubeconfig", "ns", "deployment/x", [7300], same_ports=False)
    fwd.local = {7300: int(local_server.rsplit(":", 1)[1])}
    assert fwd._healthy()


def test_backend_health_and_info_ignore_proxy(local_server: str, dead_proxy: None) -> None:
    from mockyard.testing.backend import endpoints_from_control, wait_healthy

    assert wait_healthy(local_server, 3.0)["ok"] is True
    assert endpoints_from_control(local_server).components == {}


def test_jenkins_client_ignores_proxy_for_loopback(dead_proxy: None) -> None:
    from mockyard.jenkins.client import JenkinsClient

    with JenkinsClient("http://127.0.0.1:8080") as local:
        assert local._http.trust_env is False
    with JenkinsClient("https://jenkins.example.com") as remote:
        assert remote._http.trust_env is True


def test_admin_ghes_and_component_clients_ignore_proxy_for_loopback(dead_proxy: None) -> None:
    from mockyard.serve.control import HttpHandle
    from mockyard_emulators.core.client import AdminClient, AsyncAdminClient
    from mockyard_emulators.ghes.client import GhesAdmin

    for make in (AdminClient, AsyncAdminClient, GhesAdmin,
                 lambda url: HttpHandle("ghes", url)):
        assert make("http://127.0.0.1:7300/__admin")._http.trust_env is False
        assert make("https://mockyard.example.com/__admin")._http.trust_env is True


def test_registrar_ignores_proxy_for_loopback(local_server: str, dead_proxy: None) -> None:
    from mockyard.serve.endpoint import Registrar

    registrar = Registrar(local_server, name="ghes", url="http://127.0.0.1:7301").start()
    try:
        assert registrar.registered.wait(3.0), registrar.last_error
    finally:
        registrar.stop()


def test_serve_ignores_proxy_for_loopback(local_server: str, dead_proxy: None) -> None:
    """Clients built inside ``mockyard serve`` (webhook delivery, a mock's proxy) reach loopback
    targets directly; other hosts keep the proxy."""
    import argparse
    import os

    import httpx

    from mockyard.serve.cli import dispatch

    def serve_func(args: argparse.Namespace) -> int:
        with httpx.Client() as http:
            return http.get(local_server + "/x").status_code

    assert dispatch(argparse.Namespace(serve_func=serve_func)) == 200
    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == "127.0.0.1,localhost,::1"
    with httpx.Client() as http:
        assert http._transport_for_url(httpx.URL("https://example.com/")) is not http._transport
