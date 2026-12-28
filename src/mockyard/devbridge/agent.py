"""Dev-bridge agent: runs on the laptop next to the application.

    python -m mockyard.devbridge.agent --server HOST:PORT [--port SERVICE:LOCAL ...]
                                       [--session-dir DIR] [--cidr CIDR ...]

* keeps the control connection to the server (reconnects with backoff);
* serves the preload on a unix socket in the session directory (``agent.sock``): name
  resolution through the server, synthetic addresses for cluster names, one local forwarder
  port per remote destination (TCP and UDP), listen reports;
* exposes a proxy port for programs without the preload: SOCKS5 (CONNECT and UDP ASSOCIATE,
  by name) and HTTP (CONNECT and absolute-URI requests); what does not belong to the cluster is
  dialled from the laptop, through the shell's own HTTP(S)_PROXY when it has one;
* dials the application's local port for every inbound stream the server announces.

Synthetic addresses, forwarder ports and the proxy port are kept in ``agent-state.json`` in the
session directory, so a restarted agent binds the same ports again and an application that is
still running keeps working.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import fcntl
import getpass
import hashlib
import ipaddress
import json
import os
import signal
import socket
import struct
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mockyard import __version__
from mockyard.devbridge import upstream, wire
from mockyard.devbridge.preload import LaptopSide, blocked_message
from mockyard.devbridge.wire import WireError

#: Synthetic addresses handed to the application for names the server resolves
#: (RFC 2544 benchmarking range: never routed on the internet).
SYNTHETIC_NET = ipaddress.ip_network("198.18.0.0/15")
STATE_FILE = "agent-state.json"
LOCK_FILE = "agent.lock"
SOCKET_FILE = "agent.sock"
#: macOS sun_path is 104 bytes including the terminating NUL; Linux 108.
MAX_SOCKET_PATH = 100
DEFAULT_UDP_IDLE = 60.0
#: How long an inbound stream retries the application's port (a reload restarting its listener).
DEFAULT_LOCAL_GRACE = 2.0
STREAM_TIMEOUT = 20.0
#: How long a resolve from the preload waits for a (re)connecting server.
RESOLVE_WAIT = 5.0
#: What the HTTP proxy answers for a failed connection (anything else: 502).
HTTP_STATUS = {"blocked": "403 Forbidden", "timeout": "504 Gateway Timeout"}


class AgentError(Exception):
    """A failure the developer must act on; the message says what to do."""


def say(msg: str) -> None:
    print(f"[mockyard-dev agent] {msg}", file=sys.stderr, flush=True)


def laptop_nameservers(path: str = "/etc/resolv.conf") -> list[str]:
    out: list[str] = []
    try:
        with open(path) as f:
            for line in f:
                p = line.split()
                if len(p) >= 2 and p[0] == "nameserver":
                    out.append(str(ipaddress.ip_address(p[1].split("%", 1)[0])))
    except (OSError, ValueError):
        pass
    return out


def default_session_dir(server: str) -> Path:
    return Path.cwd() / ".mockyard" / "dev" / server.replace(":", "_").replace("/", "_")


def control_socket_path(session_dir: Path) -> Path:
    """``<session>/agent.sock``, or a short stable path under /tmp when that is too long."""
    path = session_dir / SOCKET_FILE
    if len(os.fsencode(path)) <= MAX_SOCKET_PATH:
        return path
    digest = hashlib.sha256(os.fsencode(session_dir.resolve())).hexdigest()[:16]
    return Path("/tmp") / f"mockyard-dev-{os.getuid()}-{digest}.sock"


@dataclass
class AgentConfig:
    server: tuple[str, int]
    session_dir: Path
    ports: dict[int, int] = field(default_factory=dict)  # Service port -> local port
    cidrs: list[str] = field(default_factory=list)
    laptop_dns: list[str] | None = None  # None: read /etc/resolv.conf
    token: str | None = None
    proxy_port: int = 0  # 0: the persisted one, else a free one
    udp_idle: float = DEFAULT_UDP_IDLE
    local_grace: float = DEFAULT_LOCAL_GRACE
    expose_observed: bool = False
    direct: list[str] = field(default_factory=list)  # names, *.suffixes, CIDRs of the laptop
    block: bool = False  # refuse proxy requests that would be dialled from the laptop
    upstreams: upstream.Upstreams = field(default_factory=upstream.Upstreams)


class SessionLock:
    """One agent per session directory (``agent.lock``, flock + pid)."""

    def __init__(self, session_dir: Path) -> None:
        self.path = session_dir / LOCK_FILE
        self.fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                pid = os.read(fd, 32).decode().strip() or "?"
            finally:
                os.close(fd)
            raise AgentError(f"an agent is already running for this session (pid {pid}, "
                             f"session directory {self.path.parent}); stop it, or use another "
                             f"--session-dir") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.ftruncate(self.fd, 0)
            os.close(self.fd)
            self.fd = None


def running_agent_pid(session_dir: Path) -> int | None:
    """The pid of the agent holding the session lock, or None."""
    path = session_dir / LOCK_FILE
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            text = os.read(fd, 32).decode().strip()
            return int(text) if text.isdigit() else None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


class State:
    """Persisted session state: agent id, proxy port, synthetic addresses, forwarders."""

    def __init__(self, path: Path) -> None:
        self.path = path
        data: dict[str, Any] = {}
        try:
            data = json.loads(path.read_text())
            if data.get("version") != 1:
                data = {}
        except (OSError, ValueError):
            data = {}
        self.id: str = data.get("id") or uuid.uuid4().hex
        self.proxy_port: int = int(data.get("proxy_port") or 0)
        self.synthetic: dict[str, str] = dict(data.get("synthetic") or {})
        self.forwarders: dict[tuple[str, str, int], int] = {
            (f["proto"], f["host"], int(f["port"])): int(f["local"])
            for f in data.get("forwarders") or []}
        self.port_map: dict[int, int] = {int(k): int(v)
                                         for k, v in (data.get("port_map") or {}).items()}

    def save(self) -> None:
        data = {"version": 1, "id": self.id, "proxy_port": self.proxy_port,
                "synthetic": self.synthetic,
                "forwarders": [{"proto": p, "host": h, "port": port, "local": local}
                               for (p, h, port), local in sorted(self.forwarders.items())],
                "port_map": {str(k): v for k, v in self.port_map.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)


class Agent:
    def __init__(self, cfg: AgentConfig) -> None:
        self.cfg = cfg
        self.endpoint = wire.fmt_hostport(*cfg.server)
        self.session_dir = cfg.session_dir
        self.state: State | None = None
        self.lock = SessionLock(cfg.session_dir)
        self.socket_path = control_socket_path(cfg.session_dir)
        self.tasks = wire.TaskSet()
        self.cidrs = [ipaddress.ip_network(c, strict=False) for c in cfg.cidrs]
        self.laptop_dns: list[str] = []
        self.laptop = LaptopSide(cfg.direct)
        self.upstreams = cfg.upstreams
        self.connected = asyncio.Event()
        self.ever_connected = False
        self.fatal: str | None = None
        self.fatal_event = asyncio.Event()
        self.ctrl_w: asyncio.StreamWriter | None = None
        self.last_error: str | None = None
        self.servers: list[asyncio.AbstractServer] = []
        self.tcp_fwd: dict[tuple[str, int], asyncio.AbstractServer] = {}
        self.udp_fwd: dict[tuple[str, int], _UdpForwarder] = {}
        self.fwd_lock = asyncio.Lock()
        self.ports: dict[int, int] = dict(cfg.ports)
        self.listens: list[dict[str, Any]] = []
        self.listen_ok: dict[int, bool] = {}
        self.proxy_port = 0
        self._quiet: dict[str, float] = {}
        self.stats = {"tcp_streams": 0, "udp_associations": 0, "inbound": 0, "inbound_refused": 0,
                      "reconnects": 0}

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Bind everything locally and start connecting; raises :class:`AgentError`."""
        try:
            self.session_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise AgentError(f"cannot create the session directory {self.session_dir}: "
                             f"{e.strerror or e}") from None
        self.lock.acquire()
        try:
            await self._start_locked()
        except BaseException:
            await self.stop()
            raise

    async def _start_locked(self) -> None:
        preload = sys.modules.get("_mockyard_devbridge_preload")
        if preload and os.environ.get("MOCKYARD_DEV_CONTROL") == str(self.socket_path):
            preload.deactivate()  # started from a shell that sourced this session's env file
        self.state = State(self.session_dir / STATE_FILE)
        if self.state.port_map:
            for svc, local in self.state.port_map.items():
                if svc in self.ports:
                    self.ports[svc] = local
        self.laptop_dns = (list(self.cfg.laptop_dns) if self.cfg.laptop_dns is not None
                           else laptop_nameservers())
        # the preload's control socket
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()
        srv = await asyncio.start_unix_server(self._on_control, path=str(self.socket_path),
                                              limit=wire.MAX_LINE)
        os.chmod(self.socket_path, 0o600)
        self.servers.append(srv)
        # the proxy port: requested, else the one from the last run, else any
        want = self.cfg.proxy_port or self.state.proxy_port
        try:
            psrv = await asyncio.start_server(self._on_proxy, "127.0.0.1", want, backlog=1024)
        except OSError as e:
            if self.cfg.proxy_port:
                raise AgentError(f"cannot use proxy port {want}: {e.strerror or e}") from None
            say(f"proxy port {want} from the last run is taken ({e.strerror}); using a new one "
                f"(update grpc_proxy/HTTP_PROXY in env files written before)")
            psrv = await asyncio.start_server(self._on_proxy, "127.0.0.1", 0, backlog=1024)
        self.servers.append(psrv)
        self.proxy_port = psrv.sockets[0].getsockname()[1]
        self.state.proxy_port = self.proxy_port
        self.upstreams.drop_own(self.proxy_port)
        if self.upstreams.note:
            say(self.upstreams.note)
        if self.upstreams:
            names = {u.name for u in (self.upstreams.http, self.upstreams.https) if u}
            say(f"what the agent's proxy dials from this machine goes through this shell's proxy "
                f"({', '.join(sorted(names))})")
        # forwarders from the last run, on the same ports
        for (proto, host, port), local in list(self.state.forwarders.items()):
            got = await self._bind_forwarder(proto, host, port, local)
            if got != local:
                say(f"forwarder port {local} for {proto} {wire.fmt_hostport(host, port)} is "
                    f"taken; using {got}: processes started before this agent lose that "
                    f"destination until they restart")
        self.state.save()
        self.tasks.spawn(self._control_loop())

    async def wait_connected(self, timeout: float) -> None:
        """Wait for the first control connection; :class:`AgentError` with the reason."""
        waiters = [asyncio.ensure_future(self.connected.wait()),
                   asyncio.ensure_future(self.fatal_event.wait())]
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for t in waiters:
            t.cancel()
        if self.fatal:
            raise AgentError(self.fatal)
        if not self.connected.is_set():
            raise AgentError(f"cannot reach the dev bridge server at {self.endpoint} after "
                             f"{timeout:g}s ({self.last_error or 'no answer'}); check that the "
                             f"server runs and that its port is reachable from this machine "
                             f"(port-forward running?)")

    async def stop(self) -> None:
        for srv in self.servers:
            srv.close()
        for srv in self.tcp_fwd.values():
            srv.close()
        for f in self.udp_fwd.values():
            f.close()
        if self.ctrl_w is not None:
            wire.close(self.ctrl_w)
        await self.tasks.cancel_all()
        if self.state is not None:
            with contextlib.suppress(OSError):
                self.state.save()
        with contextlib.suppress(OSError):
            if self.lock.fd is not None:
                self.socket_path.unlink()
        self.lock.release()

    def _quietly(self, key: str, msg: str, every: float = 10.0) -> None:
        """Print ``msg`` at most once per ``every`` seconds per ``key``."""
        now = time.monotonic()
        if now - self._quiet.get(key, -1e9) >= every:
            self._quiet[key] = now
            say(msg)

    # ------------------------------------------------------------------ server streams

    async def open_stream(self, op: str, timeout: float = STREAM_TIMEOUT, **fields: Any
                          ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, Any]]:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(*self.cfg.server,
                                                                  limit=wire.MAX_LINE), timeout)
        except TimeoutError:
            raise WireError("unavailable", f"dev bridge server {self.endpoint}: connect timed "
                                           f"out") from None
        except OSError as e:
            raise WireError("unavailable", f"dev bridge server {self.endpoint}: "
                                           f"{e.strerror or e}") from None
        wire.tune(w)
        try:
            w.write(wire.request_line(op, self.cfg.token, **fields))
            await w.drain()
            reply = wire.parse_reply(await wire.read_line(r, timeout), self.endpoint)
        except TimeoutError:
            wire.reset(w)
            raise WireError("timeout", f"dev bridge server {self.endpoint} did not answer "
                                       f"within {timeout:g}s") from None
        except (OSError, WireError) as e:
            wire.reset(w)
            if isinstance(e, WireError):
                raise
            raise WireError("unavailable", f"dev bridge server {self.endpoint}: {e}") from None
        return r, w, reply

    # ------------------------------------------------------------------ control connection

    def identity(self) -> dict[str, Any]:
        assert self.state is not None
        try:
            user = getpass.getuser()
        except Exception:
            user = "?"
        return {"id": self.state.id, "user": user, "host": socket.gethostname(),
                "pid": os.getpid(), "mockyard": __version__}

    async def _control_loop(self) -> None:
        delay = 0.2
        while True:
            try:
                r, w, reply = await self.open_stream("ctrl", timeout=10, agent=self.identity())
            except WireError as e:
                if e.code in ("version", "auth") or (e.code == "busy" and not self.ever_connected):
                    self._fatal(e.message)
                    return
                if e.code == "bad_request" and not self.ever_connected:
                    self._fatal(e.message)
                    return
                if self.last_error != e.message:
                    say(f"cannot connect to the dev bridge server: {e.message}; retrying")
                self.last_error = e.message
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
                continue
            delay = 0.2
            if self.ever_connected:
                self.stats["reconnects"] += 1
            self.ever_connected = True
            self.last_error = None
            hb = float(reply.get("heartbeat", 5.0))
            self.ctrl_w = w
            self.connected.set()
            say(f"connected to the dev bridge server at {self.endpoint} "
                f"(Mockyard {reply.get('mockyard', '?')})")
            reason = "closed by the server"
            try:
                if self.ports:
                    w.write(wire.msg_line("listen", ports=sorted(self.ports)))
                    await w.drain()
                while True:
                    try:
                        line = await wire.read_line(r, 3 * hb)
                    except TimeoutError:
                        reason = f"no heartbeat from the server for {3 * hb:g}s"
                        break
                    if not line:
                        break
                    msg = wire.parse_msg(line)
                    if msg is None:
                        continue
                    t = msg["type"]
                    if t == "ping":
                        w.write(wire.msg_line("pong"))
                    elif t == "in":
                        self.tasks.spawn(self._inbound(int(msg["id"]), int(msg["port"])))
                    elif t == "listen_result":
                        self._listen_result(msg)
                    elif t == "bye":
                        reason = f"server said: {msg.get('reason', 'bye')}"
                        break
                    await w.drain()
            except (OSError, WireError) as e:
                reason = f"{type(e).__name__}: {e}"
            finally:
                self.connected.clear()
                self.ctrl_w = None
                wire.reset(w)
            say(f"lost the dev bridge server ({reason}); reconnecting")
            self.last_error = reason
            await asyncio.sleep(0.2)

    def _fatal(self, message: str) -> None:
        self.fatal = message
        self.fatal_event.set()
        say(f"ERROR: {message}")

    def _listen_result(self, msg: dict[str, Any]) -> None:
        port = int(msg.get("port", 0))
        ok = bool(msg.get("ok"))
        if self.listen_ok.get(port) == ok:
            return
        self.listen_ok[port] = ok
        if not ok:
            say(f"WARNING: the server cannot take inbound calls for Service port {port}: "
                f"{msg.get('error')}")

    # ------------------------------------------------------------------ inbound

    async def _dial_local(self, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        deadline = time.monotonic() + self.cfg.local_grace
        while True:
            last: OSError | None = None
            for host in ("127.0.0.1", "::1"):
                try:
                    return await asyncio.wait_for(asyncio.open_connection(host, port), 5)
                except (OSError, TimeoutError) as e:
                    last = e if isinstance(e, OSError) else OSError(errno.ETIMEDOUT, "timed out")
            if time.monotonic() >= deadline:
                raise last or OSError("unreachable")
            await asyncio.sleep(0.1)

    async def _inbound(self, sid: int, svc_port: int) -> None:
        local = self.ports.get(svc_port, svc_port)
        try:
            ar, aw = await self._dial_local(local)
        except OSError as e:
            self.stats["inbound_refused"] += 1
            reason = (f"nothing listens on 127.0.0.1:{local} ({e.strerror or e}); Service port "
                      f"{svc_port} is relayed there: start the application or fix the port "
                      f"mapping (--port {svc_port}:LOCAL)")
            self._quietly(f"in{svc_port}", f"inbound call refused: {reason}")
            if self.ctrl_w is not None:
                with contextlib.suppress(OSError):
                    self.ctrl_w.write(wire.msg_line("nak", id=sid, reason=reason))
            return
        try:
            br, bw, _ = await self.open_stream("back", id=sid)
        except WireError:
            wire.reset(aw)
            return
        self.stats["inbound"] += 1
        wire.tune(aw)
        await wire.splice(ar, aw, br, bw)

    async def on_listen(self, port: int, host: str | None, pid: Any) -> None:
        """A listen report from the preload: verify the port mapping, remap on a clear mismatch."""
        self.listens.append({"port": port, "host": host, "pid": pid})
        if port in self.ports.values():
            return
        unmatched = [s for s, local in self.ports.items() if not await _listening(local)]
        if len(unmatched) == 1:
            svc = unmatched[0]
            say(f"WARNING: the Service targets port {self.ports[svc]} but the process "
                f"listens on {port}; relaying Service port {svc} to {port}")
            self.ports[svc] = port
            if self.state is not None:
                self.state.port_map[svc] = port
                self.state.save()
            return
        if not self.ports and self.cfg.expose_observed:
            self.ports[port] = port
            if self.ctrl_w is not None:
                self.ctrl_w.write(wire.msg_line("listen", ports=[port]))
            say(f"the process listens on {port}: asked the server to take inbound calls on "
                f"{port}")
            return
        self._quietly(f"listen{port}", f"note: the process listens on {port}, which no Service "
                                       f"port targets")

    # ------------------------------------------------------------------ routing

    def target_for(self, ip: str, port: int) -> tuple[str, int] | None:
        """Where a connection to ``ip:port`` goes on the server side, or None (stays local)."""
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            return None
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        text = str(addr)
        if addr in SYNTHETIC_NET:
            assert self.state is not None
            for name, syn in self.state.synthetic.items():
                if syn == text:
                    return name, port
            return None
        if self.laptop.direct(text):
            return None
        if port == 53 and text in self.laptop_dns:
            return "@dns", 53
        if addr.is_loopback or addr.is_unspecified:
            return None
        if any(addr in n for n in self.cidrs):
            return text, port
        if port == 53:
            return text, 53
        return None

    def synthetic_for(self, name: str) -> str:
        assert self.state is not None
        key = name.lower().rstrip(".")
        if key in self.state.synthetic:
            return self.state.synthetic[key]
        used = set(self.state.synthetic.values())
        for i, addr in enumerate(SYNTHETIC_NET.hosts()):
            if i == 0:
                continue  # skip 198.18.0.1, often a router in lab networks
            if str(addr) not in used:
                self.state.synthetic[key] = str(addr)
                self.state.save()
                return str(addr)
        raise AgentError("synthetic address range exhausted")

    async def resolve(self, name: str) -> dict[str, Any]:
        assert self.state is not None
        key = name.lower().rstrip(".")
        if key in self.state.synthetic:
            return {"address": self.state.synthetic[key]}
        if not self.connected.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.connected.wait(), RESOLVE_WAIT)
        try:
            r, w, reply = await self.open_stream("resolve", host=name)
            wire.close(w)
        except WireError as e:
            if e.code == "nxdomain":
                return {"nxdomain": True}
            return {"error": e.message}
        return {"address": self.synthetic_for(name), "addresses": reply.get("addresses", [])}

    async def forwarder(self, proto: str, ip: str, port: int) -> dict[str, Any]:
        target = self.target_for(ip, port)
        if target is None:
            return {"local": None}
        host, tport = target
        async with self.fwd_lock:
            assert self.state is not None
            key = (proto, host, tport)
            if key in self.state.forwarders and ((host, tport) in (
                    self.tcp_fwd if proto == "tcp" else self.udp_fwd)):
                return {"local": self.state.forwarders[key], "target": [host, tport]}
            local = await self._bind_forwarder(proto, host, tport, 0)
            self.state.save()
        return {"local": local, "target": [host, tport]}

    async def _bind_forwarder(self, proto: str, host: str, port: int, want: int) -> int:
        assert self.state is not None
        for attempt in (want, 0) if want else (0,):
            try:
                if proto == "tcp":
                    srv = await asyncio.start_server(
                        lambda r, w: self._on_tcp_forward(host, port, r, w), "127.0.0.1",
                        attempt, backlog=1024)
                    self.tcp_fwd[(host, port)] = srv
                    local = srv.sockets[0].getsockname()[1]
                else:
                    fwd = _UdpForwarder(self, host, port)
                    await fwd.bind(attempt)
                    self.udp_fwd[(host, port)] = fwd
                    local = fwd.port
            except OSError:
                if attempt == 0:
                    raise
                continue
            self.state.forwarders[(proto, host, port)] = local
            return local
        raise AssertionError("unreachable")

    def _on_tcp_forward(self, host: str, port: int, r: asyncio.StreamReader,
                        w: asyncio.StreamWriter) -> None:
        self.tasks.spawn(self._tcp_forward(host, port, r, w))

    async def _tcp_forward(self, host: str, port: int, r: asyncio.StreamReader,
                           w: asyncio.StreamWriter) -> None:
        self.stats["tcp_streams"] += 1
        try:
            br, bw, _ = await self.open_stream("tcp", host=host, port=port)
        except WireError as e:
            dest = wire.fmt_hostport(host, port)
            self._quietly(f"tcp{dest}{e.code}", f"connection to {dest} failed on the server "
                                                f"side: {e.message} (the application sees a "
                                                f"connection reset)")
            wire.reset(w)
            return
        wire.tune(w)
        await wire.splice(r, w, br, bw)

    # ------------------------------------------------------------------ preload API

    def _on_control(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.tasks.spawn(self._control_request(r, w))

    async def _control_request(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            line = await wire.read_line(r, 10)
            req = json.loads(line) if line else {}
            res = await self.api(req if isinstance(req, dict) else {})
        except (TimeoutError, ValueError, WireError) as e:
            res = {"error": f"bad request: {e}"}
        except AgentError as e:
            res = {"error": str(e)}
        try:
            w.write((json.dumps(res) + "\n").encode())
            await w.drain()
        except OSError:
            pass
        wire.close(w)

    async def api(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        if op == "config":
            return {"synthetic_net": str(SYNTHETIC_NET), "cidrs": [str(n) for n in self.cidrs],
                    "laptop_dns": self.laptop_dns, "connected": self.connected.is_set(),
                    "proxy_port": self.proxy_port, "mockyard": __version__}
        if op == "resolve":
            return await self.resolve(str(req["name"]))
        if op == "route":
            return await self.forwarder(str(req.get("proto", "tcp")), str(req["ip"]),
                                        int(req["port"]))
        if op == "listen":
            # answered at once: the application is blocked in listen() until it hears back
            self.tasks.spawn(self.on_listen(int(req["port"]), req.get("host"), req.get("pid")))
            return {"ok": True}
        if op == "status":
            return self.status()
        return {"error": f"unknown op {op!r}"}

    def status(self) -> dict[str, Any]:
        return {"connected": self.connected.is_set(), "server": self.endpoint,
                "last_error": self.last_error, "fatal": self.fatal,
                "proxy_port": self.proxy_port, "control_socket": str(self.socket_path),
                "ports": {str(k): v for k, v in self.ports.items()}, "listens": self.listens,
                "forwarders": len(self.tcp_fwd) + len(self.udp_fwd),
                "upstream": bool(self.upstreams),
                "udp_associations_open": sum(len(f.assocs) for f in self.udp_fwd.values()),
                "stats": self.stats}

    # ------------------------------------------------------------------ proxy port

    def _on_proxy(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.tasks.spawn(self._proxy(r, w))

    async def _proxy(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            first = await r.readexactly(1)
            if first == b"\x05":
                await self._socks(r, w)
            elif first.isalpha():
                await self._http(first, r, w)
            else:
                wire.close(w)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError,
                UnicodeDecodeError):
            wire.close(w)

    async def _bridge_stream(self, op: str, host: str, port: int
                             ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        """The server's stream for a proxied destination, or None when it is the laptop's: the
        rules of the preload. In block mode the latter must be local or in ``--direct``."""
        by_ip = wire.is_ip(host)
        if by_ip:
            target = self.target_for(host, port)
            if target is None and ipaddress.ip_address(host.split("%", 1)[0]) in SYNTHETIC_NET:
                raise WireError("unreachable", f"{host} stands for no name of this session")
        else:
            target = None if self.laptop.has(host) else (host, port)
        if target is not None:
            try:
                r, w, _ = await self.open_stream(op, host=target[0], port=target[1])
                return r, w
            except WireError as e:
                if by_ip or e.code != "nxdomain":
                    raise
        if self.cfg.block and not self.laptop.has(host):
            self._quietly(f"block{host}", blocked_message(host))
            raise WireError("blocked", blocked_message(host))
        return None

    async def _dial(self, host: str, port: int, *, plain: bool = False
                    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter,
                               upstream.Upstream | None]:
        """Connect to a proxied destination. The third item is set for a ``plain`` http://
        request that goes to an upstream proxy: it is sent there with its absolute URI."""
        found = await self._bridge_stream("tcp", host, port)
        if found is not None:
            return *found, None
        up = None if self.laptop.local(host) else self.upstreams.pick(host, port, plain=plain)
        dest = wire.fmt_hostport(host, port)
        what = f"{dest} from this machine" + (f" through the proxy {up.name}" if up else "")
        w: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(STREAM_TIMEOUT):
                r, w = await asyncio.open_connection(*((up.host, up.port) if up else (host, port)),
                                                     limit=wire.MAX_LINE)
                if up is not None and not plain:
                    await up.connect(r, w, host, port)
        except BaseException as e:
            if w is not None:
                wire.reset(w)
            if isinstance(e, socket.gaierror) and up is None:
                raise WireError("nxdomain", f"{host}: known neither in the cluster nor on this "
                                            f"machine ({e.strerror or e})") from None
            if isinstance(e, TimeoutError):
                raise WireError("timeout", f"{what}: timed out") from None
            if isinstance(e, (OSError, EOFError, asyncio.LimitOverrunError)):
                code = "refused" if isinstance(e, ConnectionRefusedError) else "unreachable"
                raise WireError(code, f"{what}: {getattr(e, 'strerror', None) or e}") from None
            raise
        wire.tune(w)
        return r, w, up if plain else None

    async def _socks(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        n = (await r.readexactly(1))[0]
        methods = await r.readexactly(n)
        if 0 not in methods:
            w.write(b"\x05\xff")
            await w.drain()
            wire.close(w)
            return
        w.write(b"\x05\x00")
        _ver, cmd, _rsv, atyp = await r.readexactly(4)
        host = await _socks_addr(r, atyp)
        port = struct.unpack("!H", await r.readexactly(2))[0]
        if host is None:
            w.write(b"\x05\x08\x00\x01" + b"\0" * 6)  # address type not supported
            await w.drain()
            wire.close(w)
            return
        if cmd == 3:
            await self._socks_udp(r, w)
            return
        if cmd != 1:
            w.write(b"\x05\x07\x00\x01" + b"\0" * 6)  # command not supported (BIND)
            await w.drain()
            wire.close(w)
            return
        try:
            br, bw, _ = await self._dial(host, port)
        except WireError as e:
            code = {"blocked": 2, "nxdomain": 4, "refused": 5, "timeout": 6,
                    "unreachable": 3}.get(e.code, 1)
            w.write(bytes([5, code, 0, 1]) + b"\0" * 6)
            await w.drain()
            wire.close(w)
            return
        w.write(b"\x05\x00\x00\x01" + b"\0" * 6)
        self.stats["tcp_streams"] += 1
        await wire.splice(r, w, br, bw)

    async def _socks_udp(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        """UDP ASSOCIATE: one relay socket per association, one server stream per destination."""
        loop = asyncio.get_running_loop()
        agent = self
        queues: dict[tuple[str, int], asyncio.Queue[bytes]] = {}
        client: dict[str, Any] = {"addr": None}
        assocs: list[asyncio.Task[Any]] = []

        class Relay(asyncio.DatagramProtocol):
            transport: asyncio.DatagramTransport

            def connection_made(self, transport: asyncio.BaseTransport) -> None:
                self.transport = transport  # type: ignore[assignment]

            def datagram_received(self, data: bytes, src: Any) -> None:
                if len(data) < 10 or data[2] != 0:
                    return  # fragments are not supported
                parsed = _socks_udp_header(data)
                if parsed is None:
                    return
                host, port, hdr_len = parsed
                client["addr"] = src
                key = (host, port)
                q = queues.get(key)
                if q is None:
                    q = queues[key] = asyncio.Queue()
                    assocs.append(agent.tasks.spawn(assoc(key, data[3:hdr_len])))
                q.put_nowait(data[hdr_len:])

        async def assoc(key: tuple[str, int], addr_hdr: bytes) -> None:
            def reply(d: bytes) -> None:
                if client["addr"] is not None:
                    relay.transport.sendto(b"\0\0\0" + addr_hdr + d, client["addr"])

            class FromLaptop(asyncio.DatagramProtocol):
                def datagram_received(self, data: bytes, src: Any) -> None:
                    reply(data)

            try:
                found = await self._bridge_stream("udp", *key)
                if found is None:
                    direct, _ = await loop.create_datagram_endpoint(FromLaptop, remote_addr=key)
            except (WireError, OSError) as e:
                if not (isinstance(e, WireError) and e.code == "blocked"):  # already said
                    self._quietly(f"udp{key}", f"UDP to {wire.fmt_hostport(*key)} failed: "
                                               f"{getattr(e, 'message', e)}")
                return
            self.stats["udp_associations"] += 1
            if found is None:
                try:
                    while True:
                        direct.sendto(await queues[key].get())
                finally:
                    direct.close()
            sr, sw = found

            async def down() -> None:
                with contextlib.suppress(asyncio.IncompleteReadError, OSError):
                    while True:
                        reply(await wire.read_frame(sr))

            dt = self.tasks.spawn(down())
            try:
                while True:
                    sw.write(wire.frame(await queues[key].get()))
                    await sw.drain()
            except (OSError, ValueError):
                pass
            finally:
                dt.cancel()
                wire.close(sw)

        tr, relay = await loop.create_datagram_endpoint(Relay, local_addr=("127.0.0.1", 0))
        port = tr.get_extra_info("sockname")[1]
        w.write(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", port))
        await w.drain()
        try:
            await r.read()  # the association lives as long as the TCP connection
        finally:
            tr.close()
            for t in assocs:
                t.cancel()
            wire.close(w)

    async def _http(self, first: bytes, r: asyncio.StreamReader,
                    w: asyncio.StreamWriter) -> None:
        head = first + await r.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            await _http_error(w, "400 Bad Request", "malformed request line")
            return
        method, target, version = parts
        if method == "CONNECT":
            try:
                host, port = wire.parse_hostport(target, "CONNECT target")
            except ValueError as e:
                await _http_error(w, "400 Bad Request", str(e))
                return
            try:
                br, bw, _ = await self._dial(host, port)
            except WireError as e:
                await _http_error(w, HTTP_STATUS.get(e.code, "502 Bad Gateway"), e.message)
                return
            w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await w.drain()
            self.stats["tcp_streams"] += 1
            await wire.splice(r, w, br, bw)
            return
        if not target.lower().startswith("http://"):
            await _http_error(w, "400 Bad Request",
                              "this proxy takes CONNECT and absolute http:// URIs only")
            return
        u = urllib.parse.urlsplit(target)
        if not u.hostname:
            await _http_error(w, "400 Bad Request", "no host in the request URI")
            return
        try:
            br, bw, up = await self._dial(u.hostname, u.port or 80, plain=True)
        except WireError as e:
            await _http_error(w, HTTP_STATUS.get(e.code, "502 Bad Gateway"), e.message)
            return
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        if up is not None:
            path = f"http://{u.netloc.rpartition('@')[2]}{path}"
        out = [f"{method} {path} {version}"]
        for h in lines[1:]:
            name = h.split(":", 1)[0].strip().lower()
            if not h or name in ("proxy-connection", "connection", "keep-alive",
                                 "proxy-authorization"):
                continue
            out.append(h)
        # One request per proxied connection: the request body is relayed as bytes without
        # parsing, so the connection cannot be reused for a second request.
        out.append("Connection: close")
        auth = up.auth if up is not None else ""
        bw.write(("\r\n".join(out) + f"\r\n{auth}\r\n").encode("latin-1"))
        self.stats["tcp_streams"] += 1
        await wire.splice(r, w, br, bw)


class _UdpForwarder:
    """One local UDP port for one remote destination; one server association per local source
    socket, closed after ``udp_idle`` seconds without traffic."""

    def __init__(self, agent: Agent, host: str, port: int) -> None:
        self.agent = agent
        self.host = host
        self.dport = port
        self.port = 0
        self.transport: asyncio.DatagramTransport | None = None
        self.assocs: dict[Any, _UdpAssoc] = {}
        self.janitor: asyncio.Task[Any] | None = None

    async def bind(self, want: int) -> None:
        loop = asyncio.get_running_loop()
        fwd = self

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, src: Any) -> None:
                a = fwd.assocs.get(src)
                if a is None:
                    a = fwd.assocs[src] = _UdpAssoc(fwd, src)
                a.send(data)

            def error_received(self, exc: Exception) -> None:
                pass

        tr, _ = await loop.create_datagram_endpoint(Proto, local_addr=("127.0.0.1", want))
        self.transport = tr
        self.port = tr.get_extra_info("sockname")[1]
        self.janitor = self.agent.tasks.spawn(self._janitor())

    async def _janitor(self) -> None:
        idle = self.agent.cfg.udp_idle
        while True:
            await asyncio.sleep(min(1.0, idle / 2))
            now = time.monotonic()
            for a in list(self.assocs.values()):
                if now - a.last > idle:
                    a.close()

    def close(self) -> None:
        for a in list(self.assocs.values()):
            a.close()
        if self.transport is not None:
            self.transport.close()
        if self.janitor is not None:
            self.janitor.cancel()


class _UdpAssoc:
    def __init__(self, fwd: _UdpForwarder, src: Any) -> None:
        self.fwd = fwd
        self.src = src
        self.last = time.monotonic()
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1024)
        self.task = fwd.agent.tasks.spawn(self._run())

    def send(self, data: bytes) -> None:
        self.last = time.monotonic()
        with contextlib.suppress(asyncio.QueueFull):  # UDP: dropping under overload is fine
            self.queue.put_nowait(data)

    def close(self) -> None:
        self.task.cancel()
        if self.fwd.assocs.get(self.src) is self:
            del self.fwd.assocs[self.src]

    async def _run(self) -> None:
        agent, fwd = self.fwd.agent, self.fwd
        agent.stats["udp_associations"] += 1
        try:
            r, w, _ = await agent.open_stream("udp", host=fwd.host, port=fwd.dport)
        except WireError as e:
            dest = wire.fmt_hostport(fwd.host, fwd.dport)
            agent._quietly(f"udp{dest}{e.code}", f"UDP to {dest} failed on the server side: "
                                                 f"{e.message}")
            self.close()
            return

        async def down() -> None:
            with contextlib.suppress(asyncio.IncompleteReadError, OSError):
                while True:
                    d = await wire.read_frame(r)
                    self.last = time.monotonic()
                    if fwd.transport is not None:
                        fwd.transport.sendto(d, self.src)
            self.close()

        dt = agent.tasks.spawn(down())
        try:
            while True:
                w.write(wire.frame(await self.queue.get()))
                await w.drain()
        except (OSError, ValueError):
            pass
        finally:
            dt.cancel()
            wire.close(w)
            if fwd.assocs.get(self.src) is self:
                del fwd.assocs[self.src]


async def _listening(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 1)
        except (OSError, TimeoutError):
            continue
        wire.close(w)
        return True
    return False


async def _socks_addr(r: asyncio.StreamReader, atyp: int) -> str | None:
    if atyp == 1:
        return socket.inet_ntop(socket.AF_INET, await r.readexactly(4))
    if atyp == 4:
        return socket.inet_ntop(socket.AF_INET6, await r.readexactly(16))
    if atyp == 3:
        n = (await r.readexactly(1))[0]
        return (await r.readexactly(n)).decode("idna")
    return None


def _socks_udp_header(data: bytes) -> tuple[str, int, int] | None:
    atyp = data[3]
    try:
        if atyp == 1:
            host, off = socket.inet_ntop(socket.AF_INET, data[4:8]), 8
        elif atyp == 4:
            host, off = socket.inet_ntop(socket.AF_INET6, data[4:20]), 20
        elif atyp == 3:
            n = data[4]
            host, off = data[5:5 + n].decode("idna"), 5 + n
        else:
            return None
        port = struct.unpack("!H", data[off:off + 2])[0]
    except (ValueError, struct.error, UnicodeError):
        return None
    return host, port, off + 2


async def _http_error(w: asyncio.StreamWriter, status: str, text: str) -> None:
    body = f"mockyard dev bridge: {text}\n".encode()
    w.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n".encode() + body)
    with contextlib.suppress(OSError):
        await w.drain()
    wire.close(w)


# ----------------------------------------------------------------------------------- CLI


def parse_port_maps(items: list[str]) -> dict[int, int]:
    out = {}
    for item in items:
        svc, sep, local = item.partition(":")
        if not sep:
            svc = local = item
        if not (svc.isdigit() and local.isdigit() and 0 < int(svc) < 65536
                and 0 < int(local) < 65536):
            raise ValueError(f"invalid --port {item!r}: expected SERVICE_PORT:LOCAL_PORT")
        out[int(svc)] = int(local)
    return out


def add_agent_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--server", required=True, metavar="HOST:PORT",
                    help="the dev bridge server's agent port (e.g. a port-forward)")
    ap.add_argument("--port", action="append", default=[], metavar="SERVICE:LOCAL",
                    help="relay inbound calls for Service port SERVICE to 127.0.0.1:LOCAL "
                         "(repeatable)")
    ap.add_argument("--session-dir", type=Path,
                    help="state, lock and control socket (default ./.mockyard/dev/<server>)")
    ap.add_argument("--cidr", action="append", default=[],
                    help="cluster address range whose addresses are reached through the bridge "
                         "(repeatable; e.g. the Service and Pod CIDRs)")
    ap.add_argument("--direct", default=os.environ.get("MOCKYARD_DEV_DIRECT", ""),
                    help="comma-separated names (exact, or *.suffix) and CIDRs resolved and "
                         "reached on this machine (MOCKYARD_DEV_DIRECT)")
    ap.add_argument("--block-unknown-hosts", action="store_true",
                    default=os.environ.get("MOCKYARD_DEV_BLOCK") == "1",
                    help="refuse connections that are neither for the cluster, local nor in "
                         "--direct, instead of making them from this machine "
                         "(MOCKYARD_DEV_BLOCK=1)")
    ap.add_argument("--laptop-dns", action="append", default=None, metavar="IP",
                    help="this machine's DNS servers (default: /etc/resolv.conf); queries to "
                         "them are answered by the server's resolver")
    ap.add_argument("--token", default=os.environ.get("MOCKYARD_DEVBRIDGE_TOKEN") or None)
    ap.add_argument("--proxy-port", type=int, default=0,
                    help="SOCKS5/HTTP proxy port (default: the last one used, else any)")
    ap.add_argument("--udp-idle", type=float, default=DEFAULT_UDP_IDLE)
    ap.add_argument("--local-grace", type=float, default=DEFAULT_LOCAL_GRACE,
                    help="seconds an inbound call retries the application's port")
    ap.add_argument("--expose-observed", action="store_true",
                    help="with no --port: take inbound calls on every port the application "
                         "listens on")


def config_from_args(a: argparse.Namespace) -> AgentConfig:
    server = wire.parse_hostport(a.server, "--server")
    return AgentConfig(
        server=server, session_dir=(a.session_dir or default_session_dir(a.server)).absolute(),
        ports=parse_port_maps(a.port), cidrs=a.cidr, laptop_dns=a.laptop_dns, token=a.token,
        proxy_port=a.proxy_port, udp_idle=a.udp_idle, local_grace=a.local_grace,
        expose_observed=a.expose_observed, block=a.block_unknown_hosts,
        direct=[d.strip() for d in a.direct.split(",") if d.strip()],
        upstreams=upstream.from_env(os.environ))


async def run_agent(cfg: AgentConfig, stop: asyncio.Event | None = None,
                    connect_timeout: float | None = None,
                    on_ready: Any = None) -> int:
    """Run an agent until ``stop`` is set (or SIGTERM/SIGINT); returns an exit status."""
    agent = Agent(cfg)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    try:
        await agent.start()
        if connect_timeout:
            await agent.wait_connected(connect_timeout)
    except AgentError as e:
        say(f"ERROR: {e}")
        await agent.stop()
        return 2
    say(f"ready: control socket {agent.socket_path}, proxy 127.0.0.1:{agent.proxy_port}")
    if on_ready is not None:
        on_ready(agent)
    waiter = asyncio.ensure_future(stop.wait())
    fatal = asyncio.ensure_future(agent.fatal_event.wait())
    await asyncio.wait([waiter, fatal], return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    fatal.cancel()
    await agent.stop()
    return 2 if agent.fatal else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mockyard.devbridge.agent",
                                 description="Dev-bridge agent (laptop side).")
    add_agent_arguments(ap)
    ap.add_argument("--connect-timeout", type=float, default=0,
                    help="exit with an error if the server is not reached in time (0: retry "
                         "forever)")
    a = ap.parse_args(argv)
    try:
        cfg = config_from_args(a)
    except ValueError as e:
        ap.error(str(e))
    try:
        return asyncio.run(run_agent(cfg, connect_timeout=a.connect_timeout or None))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
