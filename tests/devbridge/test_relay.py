"""Relay behaviour through forwarders, the proxy port and inbound streams (no preload)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import socket
import struct
import threading
import time
from typing import Any

import pytest

from .conftest import free_port, pattern_bytes, wait_for

pytestmark = pytest.mark.timeout(90)
MB = 1 << 20
ECHO = "echo.default.svc.cluster.local"


# ------------------------------------------------------------------------- local apps


class LocalApp:
    """An application on the laptop side (asyncio servers in a thread)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.servers: list[Any] = []

    def serve(self, handler: Any, port: int = 0) -> int:
        async def start() -> int:
            srv = await asyncio.start_server(handler, "127.0.0.1", port, backlog=1024)
            self.servers.append(srv)
            return srv.sockets[0].getsockname()[1]
        return asyncio.run_coroutine_threadsafe(start(), self.loop).result(5)

    def close(self) -> None:
        async def stop() -> None:
            for s in self.servers:
                s.close()
        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


async def app_echo(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while d := await r.read(1 << 16):
            w.write(d)
            await w.drain()
        w.write_eof()
    except (ConnectionError, OSError):
        pass
    w.close()


async def app_eofsha(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    h, n = hashlib.sha256(), 0
    while d := await r.read(1 << 16):
        h.update(d)
        n += len(d)
    w.write(f"{n} {h.hexdigest()}\n".encode())
    await w.drain()
    w.close()


async def app_stall(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    await r.readuntil(b"\n")
    await asyncio.sleep(3)
    w.write(b"woke up\n")
    await w.drain()
    w.close()


@pytest.fixture
def app() -> Any:
    a = LocalApp()
    yield a
    a.close()


# ---------------------------------------------------------------------------- helpers


async def echo_roundtrip(port: int, payload: bytes, opener: Any = None) -> bool:
    if opener is None:
        r, w = await asyncio.open_connection("127.0.0.1", port)
    else:
        r, w = await opener()

    async def send() -> None:
        for i in range(0, len(payload), 1 << 16):
            w.write(payload[i:i + (1 << 16)])
            await w.drain()
        w.write_eof()

    sender = asyncio.ensure_future(send())
    got = bytearray()
    while d := await r.read(1 << 16):
        got += d
    await sender
    w.close()
    return bytes(got) == payload


async def socks_open(proxy: int, host: str, port: int
                     ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    r, w = await asyncio.open_connection("127.0.0.1", proxy)
    w.write(b"\x05\x01\x00")
    assert await r.readexactly(2) == b"\x05\x00"
    w.write(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + struct.pack("!H", port))
    rep = await r.readexactly(10)
    if rep[1] != 0:
        w.close()
        raise ConnectionError(f"socks reply {rep[1]}")
    return r, w


def socks_connect_code(proxy: int, host: str, port: int) -> int:
    with socket.create_connection(("127.0.0.1", proxy), 10) as s:
        s.sendall(b"\x05\x01\x00")
        assert s.recv(2) == b"\x05\x00"
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode()
                  + struct.pack("!H", port))
        return s.recv(10)[1]


def eofsha_roundtrip(port: int, size: int) -> tuple[str, float]:
    payload = pattern_bytes(size)
    t = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), 30) as s:
        view = memoryview(payload)
        for i in range(0, size, 1 << 20):
            s.sendall(view[i:i + (1 << 20)])
        s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(4096):
            data += chunk
    return data.decode().strip(), time.monotonic() - t


def expect_reset(port: int, timeout: float = 30) -> float:
    """Connect, send a request, return the seconds until the connection was reset/closed."""
    t = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout) as s:
        s.settimeout(timeout)
        with contextlib.suppress(OSError):
            s.sendall(b"hello\n")
        try:
            data = s.recv(100)
        except ConnectionResetError:
            return time.monotonic() - t
    assert data == b"", data
    return time.monotonic() - t


# ------------------------------------------------------------------------------ tests


def test_concurrent_streams(make_lab, app) -> None:
    app_port = app.serve(app_echo)
    svc = free_port()
    lab = make_lab(ports={svc: app_port})
    lab.start_server()
    lab.start_agent()
    wait_for(lambda: svc in [e["data"]["port"] for e in lab.server_events("listening")], 10,
             "inbound listener")
    fwd = lab.forward("tcp", lab.synthetic(ECHO), 7)
    proxy = lab.proxy_port()
    payload = pattern_bytes(64 * 1024)
    n = 60

    async def main() -> list[bool]:
        sem = asyncio.Semaphore(48)

        async def one(kind: str) -> bool:
            async with sem:
                if kind == "fwd":
                    return await echo_roundtrip(fwd, payload)
                if kind == "socks":
                    return await echo_roundtrip(0, payload, lambda: socks_open(proxy, ECHO, 7))
                return await echo_roundtrip(svc, payload)

        return await asyncio.gather(*(one(k) for k in ("fwd", "socks", "in") for _ in range(n)))

    results = asyncio.run(main())
    assert results.count(True) == 3 * n


def test_large_outbound_upload_with_half_close(lab) -> None:
    port = lab.forward("tcp", "10.96.0.15", 9)  # cluster CIDR address, answer after EOF
    size = 100 * MB
    line, secs = eofsha_roundtrip(port, size)
    assert line == f"{size} {hashlib.sha256(pattern_bytes(size)).hexdigest()}"
    assert secs < 30


def test_large_outbound_download(lab) -> None:
    port = lab.forward("tcp", lab.synthetic("catalog.corp.test"), 80)
    size = 100 * MB
    with socket.create_connection(("127.0.0.1", port), 30) as s:
        s.sendall(b"GET /bytes?n=%d HTTP/1.1\r\nHost: catalog.corp.test\r\n"
                  b"Connection: close\r\n\r\n" % size)
        h, got, head = hashlib.sha256(), 0, b""
        while b"\r\n\r\n" not in head:
            head += s.recv(65536)
        head, _, rest = head.partition(b"\r\n\r\n")
        h.update(rest)
        got += len(rest)
        while chunk := s.recv(1 << 20):
            h.update(chunk)
            got += len(chunk)
    assert got == size
    assert h.hexdigest() == hashlib.sha256(pattern_bytes(size)).hexdigest()


def test_large_inbound_upload_with_half_close(make_lab, app) -> None:
    svc = free_port()
    lab = make_lab(ports={svc: app.serve(app_eofsha)})
    lab.start_server()
    lab.start_agent()
    wait_for(lambda: lab.server_events("listening"), 10, "inbound listener")
    size = 100 * MB
    line, _ = eofsha_roundtrip(svc, size)
    assert line == f"{size} {hashlib.sha256(pattern_bytes(size)).hexdigest()}"


def test_application_not_listening(make_lab) -> None:
    svc = free_port()
    lab = make_lab(ports={svc: free_port()}, local_grace=0.5)
    lab.start_server()
    agent = lab.start_agent()
    wait_for(lambda: lab.server_events("listening"), 10, "inbound listener")
    secs = expect_reset(svc)
    assert 0.4 < secs < 5
    wait_for(lambda: "nothing listens on 127.0.0.1" in agent.text(), 5, "agent message")
    ev = [e["data"] for e in lab.server_events("stream") if e["data"]["direction"] == "inbound"]
    assert ev and ev[-1]["result"] == "reset" and "nothing listens" in ev[-1]["error"]


def test_outbound_failures(lab) -> None:
    proxy = lab.proxy_port()
    assert socks_connect_code(proxy, "closed.corp.test", 80) == 5  # refused
    assert socks_connect_code(proxy, "nope.corp.test", 80) == 4  # host unreachable (nxdomain)
    with socket.create_connection(("127.0.0.1", proxy), 10) as s:
        s.sendall(b"CONNECT closed.corp.test:80 HTTP/1.1\r\nHost: x\r\n\r\n")
        assert s.recv(100).startswith(b"HTTP/1.1 502")
    # through a forwarder the application's connect() succeeded: it sees a reset
    port = lab.forward("tcp", lab.synthetic("closed.corp.test"), 80)
    expect_reset(port)


def test_inbound_waits_for_agent_within_grace(make_lab, app) -> None:
    svc = free_port()
    lab = make_lab(ports={svc: app.serve(app_echo)}, grace=8)
    lab.start_server()
    lab.start_agent()
    wait_for(lambda: lab.server_events("listening"), 10, "inbound listener")
    lab.agent.stop(sig=9)
    result: dict[str, Any] = {}

    def call() -> None:
        t = time.monotonic()
        result["ok"] = asyncio.run(echo_roundtrip(svc, b"held during the outage"))
        result["secs"] = time.monotonic() - t

    th = threading.Thread(target=call)
    th.start()
    time.sleep(1.5)
    lab.start_agent()
    th.join(20)
    assert result.get("ok") is True
    assert 1.4 < result["secs"] < 8


def test_inbound_reset_after_grace(make_lab, app) -> None:
    svc = free_port()
    lab = make_lab(ports={svc: app.serve(app_echo)}, grace=1.5)
    lab.start_server()
    lab.start_agent()
    wait_for(lambda: lab.server_events("listening"), 10, "inbound listener")
    lab.agent.stop(sig=9)
    secs = expect_reset(svc)
    assert 1.4 < secs < 5


def test_server_restart_and_reconnect(make_lab, app) -> None:
    svc = free_port()
    lab = make_lab(ports={svc: app.serve(app_echo)})
    lab.start_server()
    agent = lab.start_agent()
    fwd = lab.forward("tcp", lab.synthetic(ECHO), 7)
    assert asyncio.run(echo_roundtrip(fwd, b"before"))
    lab.server.stop()
    wait_for(lambda: not lab.status()["connected"], 10, "agent noticing")
    t = time.monotonic()
    lab.start_server(port=lab.server_port)
    wait_for(lambda: lab.status()["connected"], 15, "reconnect")
    assert time.monotonic() - t < 8
    assert lab.status()["stats"]["reconnects"] >= 1
    assert asyncio.run(echo_roundtrip(fwd, b"after"))  # same forwarder port
    wait_for(lambda: lab.server_events("listening")[-1:] and
             lab.server is not None and '"kind":"listening"' in lab.server.text(), 10,
             "inbound listener after restart")
    assert asyncio.run(echo_roundtrip(svc, b"inbound after restart"))
    assert "lost the dev bridge server" in agent.text()


def test_long_stall_both_directions(make_lab, app) -> None:
    """A stream idle for many heartbeats (a breakpoint) is not cut: 3 s with 0.3 s heartbeats."""
    svc = free_port()
    lab = make_lab(ports={svc: app.serve(app_stall)}, heartbeat=0.3)
    lab.start_server()
    lab.start_agent()
    wait_for(lambda: lab.server_events("listening"), 10, "inbound listener")
    fwd = lab.forward("tcp", lab.synthetic("catalog.corp.test"), 80)
    results: dict[str, Any] = {}

    def outbound() -> None:
        with socket.create_connection(("127.0.0.1", fwd), 30) as s:
            s.sendall(b"GET /stall?s=3 HTTP/1.0\r\nHost: catalog.corp.test\r\n\r\n")
            data = b""
            while chunk := s.recv(65536):
                data += chunk
        results["out"] = data

    def inbound() -> None:
        with socket.create_connection(("127.0.0.1", svc), 30) as s:
            s.sendall(b"wait\n")
            results["in"] = s.recv(100)

    threads = [threading.Thread(target=f) for f in (outbound, inbound)]
    t = time.monotonic()
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert time.monotonic() - t >= 3
    assert results["out"].startswith(b"HTTP/1.1 200") and b'"/stall"' in results["out"]
    assert results["in"] == b"woke up\n"


def test_udp_many_sockets_no_misrouting(lab) -> None:
    fwd = lab.forward("udp", lab.synthetic(ECHO), 7)
    socks = []
    for _ in range(30):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        socks.append(s)
    try:
        # In rounds: Linux drops datagrams of a longer burst (its default receive buffer holds
        # fewer than 300, however small they are).
        for i in range(0, 10, 2):
            for k in (i, i + 1):
                for j, s in enumerate(socks):
                    s.sendto(f"{j}:{k}".encode(), ("127.0.0.1", fwd))
            for j, s in enumerate(socks):
                got = sorted(s.recvfrom(100)[0].decode() for _ in range(2))
                assert got == [f"{j}:{i}", f"{j}:{i + 1}"]
        big = pattern_bytes(9000)
        socks[0].sendto(big, ("127.0.0.1", fwd))
        assert socks[0].recvfrom(65535)[0] == big
    finally:
        for s in socks:
            s.close()


def test_udp_idle_timeout(make_lab) -> None:
    lab = make_lab(udp_idle=1)
    lab.start_server()
    lab.start_agent()
    fwd = lab.forward("udp", "10.96.0.15", 7)
    socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(5)]
    for s in socks:
        s.settimeout(5)
        s.sendto(b"x", ("127.0.0.1", fwd))
        assert s.recv(10) == b"x"
    assert lab.status()["udp_associations_open"] == 5
    wait_for(lambda: lab.status()["udp_associations_open"] == 0, 10, "idle associations closed")
    socks[0].sendto(b"again", ("127.0.0.1", fwd))
    assert socks[0].recv(10) == b"again"
    for s in socks:
        s.close()


def test_socks_udp_associate_by_name(lab) -> None:
    proxy = lab.proxy_port()
    with socket.create_connection(("127.0.0.1", proxy), 10) as ctl, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        ctl.sendall(b"\x05\x01\x00")
        assert ctl.recv(2) == b"\x05\x00"
        ctl.sendall(b"\x05\x03\x00\x01" + b"\0" * 6)
        rep = ctl.recv(10)
        assert rep[1] == 0
        relay = (socket.inet_ntoa(rep[4:8]), struct.unpack("!H", rep[8:10])[0])
        hdr = b"\0\0\0\x03" + bytes([len(ECHO)]) + ECHO.encode() + struct.pack("!H", 7)
        u.settimeout(5)
        u.sendto(hdr + b"ping", relay)
        data = u.recv(1000)
        assert data == hdr + b"ping"


def test_http_proxy(lab) -> None:
    proxy = lab.proxy_port()
    with socket.create_connection(("127.0.0.1", proxy), 10) as s:
        s.sendall(b"GET http://catalog.corp.test/abs HTTP/1.1\r\nHost: catalog.corp.test\r\n"
                  b"Proxy-Connection: keep-alive\r\n\r\n")
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    assert data.startswith(b"HTTP/1.1 200") and b'"/abs"' in data
    with socket.create_connection(("127.0.0.1", proxy), 10) as s:
        s.sendall(b"CONNECT echo.default.svc.cluster.local:7 HTTP/1.1\r\nHost: x\r\n\r\n")
        assert s.recv(100) == b"HTTP/1.1 200 Connection established\r\n\r\n"
        s.sendall(b"tunnel")
        assert s.recv(100) == b"tunnel"
