"""Loopback URLs skip the proxy variables (core/http.py and its call sites)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mockyard.core.http import loopback, trust_env
from mockyard.core.portforward import PortForward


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
