"""serve/tls.py in-process: the traps docs/poc-findings/tls.md found, each pinned by a test."""

from __future__ import annotations

import asyncio
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mockyard.core.ca import load_or_create
from mockyard.serve.supervisor import Listener, serve_listeners
from mockyard.serve.tls import DISCONNECT_REASON, LeafCache, handshake_reason, https_protocol

pytestmark = pytest.mark.timeout(60)


async def app(scope: Any, receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        return
    body = f"{scope['scheme']} {scope.get('mockyard.tls')}".encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


@contextmanager
def serving(tmp_path: Path, *, slow_start_tls: float = 0.0
            ) -> Iterator[tuple[int, Path, list[dict[str, Any]], dict[str, float]]]:
    ca = load_or_create(tmp_path / "ca")
    failures: list[dict[str, Any]] = []
    listener = Listener("t:https", app, "127.0.0.1", 0,
                        http=https_protocol(LeafCache(ca), failures.append)).bind()
    loop = asyncio.new_event_loop()
    if slow_start_tls:
        original = loop.start_tls

        async def start_tls(*args: Any, **kwargs: Any) -> Any:
            tls = await original(*args, **kwargs)
            await asyncio.sleep(slow_start_tls)  # the client's request arrives meanwhile
            return tls

        loop.start_tls = start_tls  # type: ignore[method-assign]
    stop = asyncio.Event()
    timing: dict[str, float] = {}

    async def nothing() -> None:
        return None

    async def run() -> None:
        await serve_listeners([listener], on_start=nothing, on_stop=nothing, stop=stop)
        timing["stopped"] = time.monotonic()

    thread = threading.Thread(target=loop.run_until_complete, args=(run(),), daemon=True)
    thread.start()
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", listener.port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.02)
    try:
        yield listener.port, tmp_path / "ca" / "ca.pem", failures, timing
    finally:
        timing["stop"] = time.monotonic()
        loop.call_soon_threadsafe(stop.set)
        thread.join(20)
        loop.close()


def tls_client(port: int, ca: Path, sni: str = "api.vendor.test") -> ssl.SSLSocket:
    ctx = ssl.create_default_context(cafile=str(ca))
    return ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5),
                           server_hostname=sni)


def get(tls: ssl.SSLSocket, keep_alive: bool = False) -> bytes:
    conn = "keep-alive" if keep_alive else "close"
    tls.sendall(f"GET / HTTP/1.1\r\nHost: x\r\nConnection: {conn}\r\n\r\n".encode())
    data = b""
    while b"\r\n\r\n" not in data or not data.split(b"\r\n\r\n", 1)[1]:
        chunk = tls.recv(65536)
        if not chunk:
            break
        data += chunk
    return data


def test_request_arriving_before_start_tls_returns_is_answered(tmp_path: Path) -> None:
    """asyncio can hand the first decrypted request to the protocol before ``start_tls``
    returns; it must be kept and replayed, not dropped (the client would hang)."""
    with serving(tmp_path, slow_start_tls=0.3) as (port, ca, _, _):
        with tls_client(port, ca) as tls:
            data = get(tls)
    assert data.startswith(b"HTTP/1.1 200") and b"https {'sni': 'api.vendor.test'" in data


def test_scope_has_scheme_sni_and_version(tmp_path: Path) -> None:
    with serving(tmp_path) as (port, ca, _, _), tls_client(port, ca) as tls:
        data = get(tls)
    assert b"https {'sni': 'api.vendor.test', 'version': 'TLSv1.3'}" in data


def test_failures_are_reported_with_the_sni_name(tmp_path: Path) -> None:
    with serving(tmp_path) as (port, _, failures, _):
        with pytest.raises(ssl.SSLCertVerificationError):
            ssl.create_default_context().wrap_socket(
                socket.create_connection(("127.0.0.1", port)), server_hostname="a.test")
        with socket.create_connection(("127.0.0.1", port)) as raw:
            raw.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")  # half a ClientHello
        with socket.create_connection(("127.0.0.1", port)) as raw:
            raw.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            raw.recv(10)
        expected = {("a.test", "the client does not trust the environment CA"),
                    (None, DISCONNECT_REASON),
                    (None, "plain HTTP sent to the HTTPS port (use https://, or the HTTP port)")}
        deadline = time.monotonic() + 5
        while (not expected <= {(f["sni"], f["reason"]) for f in failures}
               and time.monotonic() < deadline):
            time.sleep(0.05)
    # (the readiness probe of `serving` is a silent disconnect too)
    assert expected <= {(f["sni"], f["reason"]) for f in failures}
    assert all(f["listener"] == "https" for f in failures)
    assert any(f.get("client") == "127.0.0.1" for f in failures)


def test_an_idle_tls_client_does_not_hold_graceful_shutdown(tmp_path: Path) -> None:
    """asyncio waits 30 s for the peer's close_notify by default; the idle keep-alive client
    below never sends one, so shutdown would last uvicorn's whole graceful timeout (2 s)."""
    with serving(tmp_path) as (port, ca, _, timing):
        idle = tls_client(port, ca)
        assert get(idle, keep_alive=True).startswith(b"HTTP/1.1 200")
    took = timing["stopped"] - timing["stop"]
    idle.close()
    assert took < 1.8, took


def test_long_sni_name_gets_a_leaf_without_cn(tmp_path: Path) -> None:
    from cryptography import x509

    long = "a" * 60 + ".example.test"  # over the 64-character CN limit
    cache = LeafCache(load_or_create(tmp_path / "ca"))
    cache.context(long)  # minting would raise for a CN this long
    from mockyard.core.ca import mint_leaf

    leaf = mint_leaf(cache.ca, cache.leaf_key, [long])
    assert leaf.subject == x509.Name([])
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.critical and san.value.get_values_for_type(x509.DNSName) == [long]


def test_handshake_reason_table() -> None:
    err = ssl.SSLError(1, "x")
    err.reason = "TLSV1_ALERT_UNKNOWN_CA"  # type: ignore[misc]
    assert handshake_reason(err) == "the client does not trust the environment CA"
    assert handshake_reason(ConnectionResetError()) == DISCONNECT_REASON
    assert handshake_reason(TimeoutError()).startswith("the client did not complete")
