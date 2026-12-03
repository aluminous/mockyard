"""`notify_url`: every finished release is POSTed to an outside system; over HTTPS the
stand-in trusts what `SSL_CERT_FILE` names (in a cluster: ConfigMap `mockyard-ca`)."""

from __future__ import annotations

import asyncio
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from mockyard.core.ca import load_or_create, mint_leaf
from mockyard.standin import Standin, load_config
from mockyard.standin.releases import Release


def _https_server(tmp_path: Path, received: list[dict[str, Any]]) -> ThreadingHTTPServer:
    ca = load_or_create(tmp_path / "ca")
    key = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "leaf.pem").write_bytes(
        mint_leaf(ca, key, ["localhost"]).public_bytes(serialization.Encoding.PEM))
    (tmp_path / "leaf-key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(json.loads(body))
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf-key.pem")
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.parametrize("trusted", [True, False])
def test_finished_release_is_posted_over_https(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              trusted: bool) -> None:
    received: list[dict[str, Any]] = []
    srv = _https_server(tmp_path, received)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca" / "ca.pem"))
    else:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    url = f"https://localhost:{srv.server_address[1]}/v1/releases"

    async def run() -> Release:
        standin = Standin(load_config(environ={
            "STANDIN_NOTIFY_URL": url, "STANDIN_GITHUB__CHECK_RUN": "false",
            "STANDIN_GITHUB__COMMENT_ON_FINISH": "false", "STANDIN_HTTP__RETRIES": "0"}))
        try:
            rel = Release("r1", "acme/app", "a" * 40, "pull_request", 0.0)
            rel.finish(1.0, "rolled_out")
            await standin._comment(rel)
            return rel
        finally:
            await standin.client.aclose()

    try:
        rel = asyncio.run(run())
    finally:
        srv.shutdown()
    last = rel.timeline[-1]
    if trusted:
        assert last["kind"] == "notify" and last["status"] == 202
        assert received == [{"release": "r1", "repo": "acme/app", "sha": "a" * 40,
                             "state": "rolled_out", "reason": None}]
    else:  # never raises: the failure is on the timeline
        assert last["kind"] == "notify_failed" and "CERTIFICATE_VERIFY_FAILED" in last["error"]
        assert received == []
