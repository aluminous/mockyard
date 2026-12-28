"""Dev-bridge test lab: a fake cluster in a thread, server and agent as real processes.

Everything runs on 127.0.0.1 with dynamic ports. The server emulates "where it runs" with
``--hosts`` (cluster names), ``--map-address`` (cluster addresses -> the fake services here),
``--refuse-unmapped`` (no real network) and ``--dns-upstream`` (the pod's DNS server).

Fake cluster (address as the application sees it -> service in this process):

* ``catalog.corp.test`` 10.96.0.11:80, ``gate.default.svc.cluster.local`` 10.96.0.12:80 (HTTP)
* ``secure.corp.test`` 10.96.0.14:443 and ``target-a-control-plane`` 10.96.0.14:6443 (HTTPS,
  certificate from a test CA; ``/version`` and ``/api/v1/namespaces/default/pods`` answer like a
  Kubernetes API server for a bearer token)
* ``grpc.corp.test`` 10.96.0.16:50051 (only when a test maps it to a gRPC server)
* ``echo.default.svc.cluster.local`` 10.96.0.15: TCP echo :7, TCP "answer after EOF" :9,
  UDP echo :7
* ``closed.corp.test`` 10.96.0.20 (nothing listens: refused)
* cluster DNS 10.96.0.10:53 (also the server's resolver), corporate DNS 10.97.0.53:53
* the laptop's DNS server is 192.0.2.53 (given to the agent; nothing real behind it)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mockyard.devbridge.run import bridge_env

from . import dnsmsg

PY = sys.executable
LAPTOP = str(Path(__file__).with_name("laptop.py"))
CIDRS = ["10.96.0.0/16", "10.97.0.0/16"]
LAPTOP_DNS = "192.0.2.53"
SEARCH = "default.svc.cluster.local,svc.cluster.local,cluster.local"
GIT_REPO = {"info/refs": b"%s\trefs/heads/main\n" % (b"ab" * 20), "HEAD": b"ref: refs/heads/main\n"}
PATTERN = hashlib.sha256(b"mockyard").digest() * 2048  # 64 KiB


def shell_env() -> dict[str, str]:
    """This process's environment without a bridge's or a proxy's variables."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith("MOCKYARD_DEV") and not k.lower().endswith("_proxy")}


def free_port(kinds: tuple[int, ...] = (socket.SOCK_STREAM,)) -> int:
    """A port free for every socket kind in ``kinds`` on 127.0.0.1."""
    for _ in range(200):
        with socket.socket(socket.AF_INET, kinds[0]) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        ok = True
        for kind in kinds:
            with socket.socket(socket.AF_INET, kind) as s:
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    ok = False
        if ok:
            return port
    raise RuntimeError("no free port")


def wait_for(pred: Any, timeout: float = 10.0, what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def pattern_bytes(n: int) -> bytes:
    reps = n // len(PATTERN) + 1
    return (PATTERN * reps)[:n]


# ----------------------------------------------------------------------------- fake cluster


ZONE_CLUSTER: dict[str, dict[int, list[str]]] = {
    "catalog.corp.test": {dnsmsg.A: ["10.96.0.11"], dnsmsg.TXT: ["catalog"]},
    "_http._tcp.catalog.corp.test": {dnsmsg.SRV: ["0 5 80 catalog.corp.test"]},
    "gate.default.svc.cluster.local": {dnsmsg.A: ["10.96.0.12"]},
    "echo.default.svc.cluster.local": {dnsmsg.A: ["10.96.0.15"], dnsmsg.AAAA: ["fd00:96::15"]},
    "big.corp.test": {dnsmsg.A: [f"10.96.1.{i}" for i in range(1, 41)]},
}
ZONE_CORP: dict[str, dict[int, list[str]]] = {
    "catalog.corp.test": {dnsmsg.A: ["10.97.1.1"]},
}


class FakeCluster:
    def __init__(self, certdir: Path | None) -> None:
        self.certdir = certdir
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.ports: dict[str, int] = {}
        self._closers: list[Any] = []

    def start(self) -> None:
        self.thread.start()
        asyncio.run_coroutine_threadsafe(self._start(), self.loop).result(10)

    def stop(self) -> None:
        async def close() -> None:
            for c in self._closers:
                c.close()
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(close(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)

    async def _tcp(self, name: str, handler: Any, port: int = 0, ssl_ctx: Any = None) -> int:
        srv = await asyncio.start_server(handler, "127.0.0.1", port, ssl=ssl_ctx, backlog=1024)
        self._closers.append(srv)
        self.ports[name] = srv.sockets[0].getsockname()[1]
        return self.ports[name]

    async def _udp(self, name: str, factory: Any, port: int) -> None:
        tr, _ = await self.loop.create_datagram_endpoint(factory, local_addr=("127.0.0.1", port))
        self._closers.append(tr)
        self.ports[name] = port

    async def _start(self) -> None:
        await self._tcp("http", self.http)
        if self.certdir is not None:
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.load_cert_chain(self.certdir / "server.crt", self.certdir / "server.key")
            await self._tcp("https", self.http, ssl_ctx=ctx)
        await self._tcp("eofsha", self.eofsha)
        both = free_port((socket.SOCK_STREAM, socket.SOCK_DGRAM))
        await self._tcp("echo", self.echo, both)
        await self._udp("udpecho", _UdpEcho, both)
        for name, zone in (("dns_cluster", ZONE_CLUSTER), ("dns_corp", ZONE_CORP)):
            p = free_port((socket.SOCK_STREAM, socket.SOCK_DGRAM))
            await self._tcp(name, lambda r, w, z=zone: self.dns_tcp(r, w, z), p)
            await self._udp(name, lambda z=zone: _UdpDns(z), p)

    async def echo(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while d := await r.read(1 << 16):
                w.write(d)
                await w.drain()
            w.write_eof()
        except (ConnectionError, OSError):
            pass
        w.close()

    async def eofsha(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        """Answers only after the client half-closes: '<bytes> <sha256>'."""
        h, n = hashlib.sha256(), 0
        try:
            while d := await r.read(1 << 16):
                h.update(d)
                n += len(d)
            w.write(f"{n} {h.hexdigest()}\n".encode())
            await w.drain()
        except (ConnectionError, OSError):
            pass
        w.close()

    async def http(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = (await r.readuntil(b"\r\n\r\n")).decode("latin-1")
                lines = head.split("\r\n")
                method, target, version = lines[0].split(" ", 2)
                headers = {k.strip().lower(): v.strip() for k, _, v in
                           (ln.partition(":") for ln in lines[1:] if ":" in ln)}
                n = int(headers.get("content-length", "0"))
                body = await r.readexactly(n) if n else b""
                u = urllib.parse.urlsplit(target)
                q = dict(urllib.parse.parse_qsl(u.query))
                if u.path == "/stall":
                    await asyncio.sleep(float(q.get("s", "1")))
                if u.path.startswith("/repo.git/"):  # git's "dumb" HTTP protocol: plain files
                    data = GIT_REPO.get(u.path.removeprefix("/repo.git/"))
                    w.write(b"HTTP/1.1 %s\r\nContent-Type: text/plain\r\nContent-Length: %d"
                            b"\r\n\r\n" % (b"200 OK" if data else b"404 Not Found",
                                            len(data or b"")) + (data or b""))
                elif u.path.rstrip("/") == "/version" or u.path.startswith("/api/"):
                    await self.kube(w, u.path.rstrip("/"), headers)
                elif u.path == "/bytes":
                    size = int(q["n"])
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                            b"Content-Length: %d\r\n\r\n" % size)
                    sent = 0
                    while sent < size:
                        chunk = PATTERN[:min(len(PATTERN), size - sent)]
                        w.write(chunk)
                        sent += len(chunk)
                        await w.drain()
                else:
                    payload = json.dumps({"host": headers.get("host", ""), "path": u.path,
                                          "method": method, "len": len(body),
                                          "sha256": hashlib.sha256(body).hexdigest()}).encode()
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            b"Content-Length: %d\r\n\r\n" % len(payload) + payload)
                    await w.drain()
                if headers.get("connection", "").lower() == "close" or version == "HTTP/1.0":
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            pass
        with contextlib.suppress(Exception):
            w.close()

    async def kube(self, w: asyncio.StreamWriter, path: str, headers: dict[str, str]) -> None:
        """Just enough of a Kubernetes API server for the official client."""
        if headers.get("authorization") != "Bearer test-token":
            status, body = "401 Unauthorized", {"kind": "Status", "code": 401}
        elif path == "/version":
            status, body = "200 OK", {"major": "1", "minor": "31", "gitVersion": "v1.31.0-fake",
                                      "gitCommit": "0" * 40, "gitTreeState": "clean",
                                      "buildDate": "2026-01-01T00:00:00Z", "goVersion": "go1.24",
                                      "compiler": "gc", "platform": "linux/arm64"}
        elif path.endswith("/pods"):
            status, body = "200 OK", {"kind": "PodList", "apiVersion": "v1", "metadata": {},
                                      "items": [{"metadata": {"name": "fake-pod",
                                                              "namespace": "default"}}]}
        else:
            status, body = "404 Not Found", {"kind": "Status", "code": 404}
        data = json.dumps(body).encode()
        w.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        await w.drain()

    async def dns_tcp(self, r: asyncio.StreamReader, w: asyncio.StreamWriter,
                      zone: dict[str, dict[int, list[str]]]) -> None:
        try:
            while True:
                n = int.from_bytes(await r.readexactly(2), "big")
                resp = dnsmsg.build_response(await r.readexactly(n), zone, udp=False)
                w.write(len(resp).to_bytes(2, "big") + resp)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        w.close()


class _UdpEcho(asyncio.DatagramProtocol):
    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.transport.sendto(data, addr)


class _UdpDns(asyncio.DatagramProtocol):
    def __init__(self, zone: dict[str, dict[int, list[str]]]) -> None:
        self.zone = zone

    def connection_made(self, transport: Any) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: Any) -> None:
        with contextlib.suppress(Exception):
            self.transport.sendto(dnsmsg.build_response(data, self.zone, udp=True), addr)


def make_certs(d: Path) -> Path | None:
    """A test CA and a server certificate for the cluster names (openssl CLI)."""
    openssl = shutil.which("openssl")
    if openssl is None:
        return None
    d.mkdir(parents=True, exist_ok=True)

    def run(*args: str) -> None:
        subprocess.run([openssl, *args], cwd=d, check=True, capture_output=True)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
        "-days", "2", "-subj", "/CN=mockyard devbridge test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
        "-subj", "/CN=secure.corp.test")
    (d / "ext.cnf").write_text(
        "subjectAltName=DNS:secure.corp.test,DNS:target-a-control-plane\nbasicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
    run("x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
        "-CAcreateserial", "-out", "server.crt", "-days", "2", "-extfile", "ext.cnf")
    return d


# ------------------------------------------------------------------------------- processes


class Proc:
    def __init__(self, name: str, argv: list[str], log: Path, env: dict[str, str] | None = None,
                 cwd: Path | None = None) -> None:
        self.name = name
        self.log = log
        self.logf = open(log, "ab")
        e = {**shell_env(), **(env or {})}
        self.popen = subprocess.Popen(argv, stdout=self.logf, stderr=subprocess.STDOUT, env=e,
                                      cwd=cwd, start_new_session=True)

    def text(self) -> str:
        return self.log.read_text(errors="replace")

    def alive(self) -> bool:
        return self.popen.poll() is None

    def stop(self, sig: int = signal.SIGTERM, timeout: float = 10) -> int:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.popen.pid, sig)
        try:
            code = self.popen.wait(timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.popen.pid, signal.SIGKILL)
            code = self.popen.wait(5)
        self.logf.close()
        return code


def _control(path: Path, req: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall((json.dumps(req) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


class Lab:
    """A server + agent pair against the shared fake cluster. Everything it starts is stopped by
    :meth:`close` (the fixture calls it also when the test fails)."""

    def __init__(self, cluster: FakeCluster, workdir: Path, *, grace: float = 10,
                 heartbeat: float = 1.0, udp_idle: float = 60, local_grace: float = 0.5,
                 ports: dict[int, int] | None = None, token: str | None = None,
                 laptop_dns: list[str] | None = None) -> None:
        self.cluster = cluster
        self.workdir = workdir
        self.session = Path(tempfile.mkdtemp(prefix="mydb-", dir="/tmp"))
        self.grace = grace
        self.heartbeat = heartbeat
        self.udp_idle = udp_idle
        self.local_grace = local_grace
        self.ports = dict(ports or {})
        self.token = token
        self.laptop_dns = [LAPTOP_DNS] if laptop_dns is None else laptop_dns
        self.procs: list[Proc] = []
        self.server: Proc | None = None
        self.agent: Proc | None = None
        self.server_port = 0
        self._n = 0
        p = cluster.ports
        hosts = workdir / "hosts"
        hosts.write_text(textwrap.dedent("""\
            10.96.0.11 catalog.corp.test
            10.96.0.12 gate.default.svc.cluster.local
            10.96.0.14 secure.corp.test target-a-control-plane
            10.96.0.16 grpc.corp.test
            10.96.0.15 echo.default.svc.cluster.local
            10.96.0.20 closed.corp.test
            """))
        self.server_args = [
            "--host", "127.0.0.1", "--listen-host", "127.0.0.1", "--hosts", str(hosts),
            "--search", SEARCH, "--ndots", "5", "--refuse-unmapped",
            "--dns-upstream", f"127.0.0.1:{p['dns_cluster']}",
            "--grace", str(grace), "--heartbeat", str(heartbeat), "--udp-idle", str(udp_idle),
            "--map-address", f"10.96.0.11:80=127.0.0.1:{p['http']}",
            "--map-address", f"10.96.0.12:80=127.0.0.1:{p['http']}",
            "--map-address", f"10.96.0.15:7=127.0.0.1:{p['echo']}",
            "--map-address", f"10.96.0.15:9=127.0.0.1:{p['eofsha']}",
            "--map-address", f"10.96.0.10:53=127.0.0.1:{p['dns_cluster']}",
            "--map-address", f"10.97.0.53:53=127.0.0.1:{p['dns_corp']}",
        ]
        if "https" in p:
            self.server_args += ["--map-address", f"10.96.0.14:443=127.0.0.1:{p['https']}",
                                 "--map-address", f"10.96.0.14:6443=127.0.0.1:{p['https']}"]
        if token:
            self.server_args += ["--token", token]

    def _log(self, name: str) -> Path:
        self._n += 1
        return self.workdir / f"{self._n:02d}-{name}.log"

    # -------------------------------------------------------------- server

    def start_server(self, port: int | None = None, extra: list[str] | None = None) -> Proc:
        port = port if port is not None else (self.server_port or 0)
        log = self._log("server")
        proc = Proc("server", [PY, "-m", "mockyard.devbridge.server", "--port", str(port),
                               *self.server_args, *(extra or [])], log)
        self.procs.append(proc)

        def started() -> int | None:
            if not proc.alive():
                raise AssertionError(f"server exited {proc.popen.returncode}:\n{proc.text()}")
            for line in proc.text().splitlines():
                if line.startswith("{") and '"kind":"started"' in line:
                    return int(json.loads(line)["data"]["port"])
            return None

        self.server_port = wait_for(started, 15, "server start")
        self.server = proc
        return proc

    def server_events(self, kind: str | None = None) -> list[dict[str, Any]]:
        out = []
        for proc in self.procs:
            if proc.name != "server":
                continue
            for line in proc.text().splitlines():
                if line.startswith("{"):
                    ev = json.loads(line)
                    if kind is None or ev["kind"] == kind:
                        out.append(ev)
        return out

    # -------------------------------------------------------------- agent

    def agent_argv(self, extra: list[str] | None = None) -> list[str]:
        argv = ["--server", f"127.0.0.1:{self.server_port}", "--session-dir", str(self.session),
                "--udp-idle", str(self.udp_idle), "--local-grace", str(self.local_grace)]
        for ip in self.laptop_dns:  # empty: the agent reads /etc/resolv.conf
            argv += ["--laptop-dns", ip]
        for c in CIDRS:
            argv += ["--cidr", c]
        for svc, local in self.ports.items():
            argv += ["--port", f"{svc}:{local}"]
        if self.token:
            argv += ["--token", self.token]
        return argv + (extra or [])

    def start_agent(self, extra: list[str] | None = None, wait: bool = True,
                    env: dict[str, str] | None = None) -> Proc:
        proc = Proc("agent", [PY, LAPTOP, "mockyard.devbridge.agent", *self.agent_argv(extra)],
                    self._log("agent"), env=env)
        self.procs.append(proc)
        self.agent = proc
        if wait:
            wait_for(lambda: self._connected(proc), 15, "agent connection")
        return proc

    def _connected(self, proc: Proc) -> bool:
        if not proc.alive():
            raise AssertionError(f"agent exited {proc.popen.returncode}:\n{proc.text()}")
        try:
            return bool(self.status().get("connected"))
        except OSError:
            return False

    @property
    def control(self) -> Path:
        return self.session / "agent.sock"

    def call(self, req: dict[str, Any]) -> dict[str, Any]:
        return _control(self.control, req)

    def status(self) -> dict[str, Any]:
        return self.call({"op": "status"})

    def proxy_port(self) -> int:
        return int(self.status()["proxy_port"])

    def forward(self, proto: str, ip: str, port: int) -> int:
        res = self.call({"op": "route", "proto": proto, "ip": ip, "port": port})
        assert res.get("local"), res
        return int(res["local"])

    def synthetic(self, name: str) -> str:
        res = self.call({"op": "resolve", "name": name})
        assert "address" in res, res
        return str(res["address"])

    # -------------------------------------------------------------- application processes

    def env(self, **extra: str) -> dict[str, str]:
        status = self.status()
        e = {**shell_env(), **bridge_env(self.control, status["proxy_port"],
                                         upstream=status["upstream"])}
        if self.cluster.certdir is not None:
            e["SSL_CERT_FILE"] = str(self.cluster.certdir / "ca.crt")
        e.update(extra)
        return e

    def run_py(self, code: str, timeout: float = 30, env: dict[str, str] | None = None,
               check: bool = True, cwd: Path | None = None,
               prelude: str = "") -> subprocess.CompletedProcess[str]:
        script = self.workdir / f"app-{time.monotonic_ns()}.py"
        script.write_text(textwrap.dedent(prelude) + textwrap.dedent(code))
        p = subprocess.run([PY, str(script)], env=env if env is not None else self.env(),
                           capture_output=True, text=True, timeout=timeout, cwd=cwd)
        if check and p.returncode != 0:
            raise AssertionError(f"exit {p.returncode}\nstdout:\n{p.stdout}\nstderr:\n{p.stderr}")
        return p

    def spawn_py(self, code: str, env: dict[str, str] | None = None, name: str = "app") -> Proc:
        script = self.workdir / f"{name}-{time.monotonic_ns()}.py"
        script.write_text(textwrap.dedent(code))
        proc = Proc(name, [PY, "-u", str(script)], self._log(name),
                    env=env if env is not None else self.env())
        self.procs.append(proc)
        return proc

    def close(self) -> None:
        for proc in reversed(self.procs):
            if proc.alive():
                proc.stop()
            elif not proc.logf.closed:
                proc.logf.close()
        shutil.rmtree(self.session, ignore_errors=True)


@pytest.fixture(scope="session")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[FakeCluster]:
    certdir = make_certs(tmp_path_factory.mktemp("certs"))
    c = FakeCluster(certdir)
    c.start()
    yield c
    c.stop()


@pytest.fixture
def make_lab(cluster: FakeCluster, tmp_path: Path) -> Iterator[Any]:
    labs: list[Lab] = []

    def make(**kw: Any) -> Lab:
        d = tmp_path / f"lab{len(labs)}"
        d.mkdir()
        lab = Lab(cluster, d, **kw)
        labs.append(lab)
        return lab

    yield make
    for lab in labs:
        lab.close()


@pytest.fixture
def lab(make_lab: Any) -> Lab:
    """A connected server + agent pair."""
    lab = make_lab()
    lab.start_server()
    lab.start_agent()
    return lab
