"""Dev-bridge server: runs where the application's pod would run.

    python -m mockyard.devbridge.server [--port 7070] [--listen 8080 ...] [--token T]

It relays the laptop agent's outbound streams (TCP by name, UDP associations, DNS) from where it
runs, listens on the application's Service ports and hands every inbound connection to the agent.
One agent at a time. Logs one JSON object per line on stdout (``source``/``kind``/``data``, the
shape of Mockyard journal events) and answers ``GET /healthz`` on its bridge port.

The ``--hosts``/``--search``/``--map-address``/``--refuse-unmapped``/``--dns-upstream`` options
emulate "where the server runs" on one machine (tests, local experiments); a server in a pod
needs none of them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import ipaddress
import itertools
import json
import os
import signal
import socket
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from mockyard import __version__
from mockyard.devbridge import wire
from mockyard.devbridge.wire import WireError

DEFAULT_PORT = 7070
#: How long an inbound connection waits for an agent that is away (restarting, reconnecting).
DEFAULT_GRACE = 15.0
DEFAULT_HEARTBEAT = 5.0
DEFAULT_UDP_IDLE = 60.0
CONNECT_TIMEOUT = 10.0
#: How long the agent has to answer an inbound stream with its data connection or a refusal.
INBOUND_ANSWER_TIMEOUT = 30.0
#: Inbound connections waiting for an agent at once; beyond that callers are reset at once
#: instead of piling up behind an absent agent.
MAX_PENDING_INBOUND = 512
#: Listen backlog for every listener (the kernel caps it: 128 on macOS, 4096 on Linux).
BACKLOG = 1024


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    listen_host: str = "0.0.0.0"
    listen_ports: list[int] = field(default_factory=list)
    token: str | None = None
    grace: float = DEFAULT_GRACE
    heartbeat: float = DEFAULT_HEARTBEAT
    udp_idle: float = DEFAULT_UDP_IDLE
    # emulation of "where the server runs" (tests, local experiments)
    hosts: dict[str, list[str]] | None = None
    search: list[str] = field(default_factory=list)
    ndots: int = 1
    address_map: dict[tuple[str, int], tuple[str, int]] = field(default_factory=dict)
    refuse_unmapped: bool = False
    dns_upstream: tuple[str, int] | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(kind: str, **data: Any) -> None:
    """One JSON line on stdout: ``{"ts", "source": "devbridge-server", "kind", "data"}``."""
    line = json.dumps({"ts": _now(), "source": "devbridge-server", "kind": kind, "data": data},
                      separators=(",", ":"), default=str)
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def _peer(writer: asyncio.StreamWriter) -> str:
    p = writer.get_extra_info("peername")
    return wire.fmt_hostport(p[0], p[1]) if isinstance(p, tuple) and len(p) >= 2 else "?"


def read_resolv_conf(path: str = "/etc/resolv.conf") -> dict[str, Any]:
    conf: dict[str, Any] = {"nameservers": [], "search": [], "ndots": 1}
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if not parts or parts[0].startswith(("#", ";")):
                    continue
                if parts[0] == "nameserver" and len(parts) > 1:
                    conf["nameservers"].append(parts[1].split("%", 1)[0])
                elif parts[0] in ("search", "domain"):
                    conf["search"] = parts[1:]
                elif parts[0] == "options":
                    for opt in parts[1:]:
                        if opt.startswith("ndots:") and opt[6:].isdigit():
                            conf["ndots"] = int(opt[6:])
    except OSError:
        pass
    return conf


class Resolver:
    """Name resolution where the server runs: ``getaddrinfo`` (the pod's resolver, search list
    and ndots), or a hosts table with the same search rules when emulating."""

    def __init__(self, cfg: ServerConfig) -> None:
        self.cfg = cfg

    async def resolve(self, host: str) -> list[str]:
        if wire.is_ip(host):
            return [host]
        if self.cfg.hosts is not None:
            return self._from_hosts(host)
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise WireError("nxdomain", f"{host}: {e.strerror or e}") from None
        return list(dict.fromkeys(str(i[4][0]) for i in infos))

    def _from_hosts(self, host: str) -> list[str]:
        hosts = self.cfg.hosts or {}
        name = host.lower()
        if name.endswith("."):
            candidates = [name.rstrip(".")]
        else:
            searched = [f"{name}.{d}" for d in self.cfg.search]
            candidates = ([name, *searched] if name.count(".") >= self.cfg.ndots
                          else [*searched, name])
        for c in candidates:
            if c in hosts:
                return list(hosts[c])
        raise WireError("nxdomain", f"{host}: name not known")

    def dns_server(self) -> tuple[str, int]:
        if self.cfg.dns_upstream:
            return self.cfg.dns_upstream
        ns = read_resolv_conf()["nameservers"]
        if not ns:
            raise WireError("unreachable", "the server has no nameserver in /etc/resolv.conf")
        return ns[0], 53


@dataclass
class AgentConn:
    ident: dict[str, Any]
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    since: str
    last_seen: float

    @property
    def id(self) -> str:
        return str(self.ident.get("id", ""))

    def describe(self) -> str:
        i = self.ident
        return (f"{i.get('user', '?')}@{i.get('host', '?')} pid {i.get('pid', '?')} "
                f"(session {self.id[:8] or '?'}, connected since {self.since})")


class Server:
    def __init__(self, cfg: ServerConfig) -> None:
        self.cfg = cfg
        self.resolver = Resolver(cfg)
        self.tasks = wire.TaskSet()
        self.agent: AgentConn | None = None
        self.agent_ready = asyncio.Event()
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.waiting_inbound = 0
        self.ids = itertools.count(1)
        self.listeners: dict[int, asyncio.Server] = {}
        self.bridge: asyncio.Server | None = None
        self.started = time.monotonic()
        self.stats = {"outbound_tcp": 0, "outbound_udp": 0, "inbound": 0, "inbound_refused": 0}
        self.stopping = False

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        for port in self.cfg.listen_ports:
            err = await self.listen_inbound(port)
            if err:
                raise SystemExit(f"mockyard devbridge server: {err}")
        try:
            self.bridge = await asyncio.start_server(self.on_conn, self.cfg.host, self.cfg.port,
                                                     backlog=BACKLOG, limit=wire.MAX_LINE)
        except OSError as e:
            raise SystemExit(f"mockyard devbridge server: cannot listen on "
                             f"{wire.fmt_hostport(self.cfg.host, self.cfg.port)} for agents: "
                             f"{e.strerror or e}") from None
        port = self.bridge.sockets[0].getsockname()[1]
        self.cfg.port = port
        log("started", port=port, protocol=wire.PROTOCOL_VERSION, mockyard=__version__,
            listen=sorted(self.listeners), pid=os.getpid())

    async def stop(self) -> None:
        self.stopping = True
        if self.bridge:
            self.bridge.close()
        for srv in self.listeners.values():
            srv.close()
        if self.agent:
            with contextlib.suppress(Exception):
                self.agent.writer.write(wire.msg_line("bye", reason="server shutting down"))
                await asyncio.wait_for(self.agent.writer.drain(), 1)
        await self.tasks.cancel_all()
        log("stopped")

    # ------------------------------------------------------------------ inbound

    async def listen_inbound(self, port: int) -> str | None:
        """Listen on a Service port; returns an error message or None."""
        if port in self.listeners:
            return None
        try:
            srv = await asyncio.start_server(lambda r, w: self.on_inbound(port, r, w),
                                             self.cfg.listen_host, port, backlog=BACKLOG)
        except OSError as e:
            msg = (f"cannot listen on port {port} for inbound calls: {e.strerror or e}"
                   + (" (another process in the pod holds it)"
                      if e.errno == errno.EADDRINUSE else ""))
            log("listen_failed", port=port, error=msg)
            return msg
        self.listeners[port] = srv
        log("listening", port=port)
        return None

    def on_inbound(self, port: int, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.tasks.spawn(self._inbound(port, r, w))

    async def _inbound(self, port: int, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        start = time.monotonic()
        peer = _peer(w)
        wire.tune(w)

        def done(result: str, up: int = 0, down: int = 0, error: str | None = None) -> None:
            log("stream", direction="inbound", proto="tcp", peer=peer, port=port,
                bytes_in=up, bytes_out=down, duration_ms=round((time.monotonic() - start) * 1e3),
                result=result, **({"error": error} if error else {}))

        if self.waiting_inbound >= MAX_PENDING_INBOUND:
            wire.reset(w)
            done("reset", error="too many inbound connections waiting for the agent")
            return
        self.waiting_inbound += 1
        try:
            try:
                await asyncio.wait_for(self.agent_ready.wait(), self.cfg.grace)
            except TimeoutError:
                wire.reset(w)
                done("reset", error=f"no agent connected within {self.cfg.grace:g}s")
                return
            sid = next(self.ids)
            fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self.pending[sid] = fut
            try:
                agent = self.agent
                if agent is None:
                    raise ConnectionError("agent went away")
                agent.writer.write(wire.msg_line("in", id=sid, port=port))
                await agent.writer.drain()
                kind, value = await asyncio.wait_for(fut, INBOUND_ANSWER_TIMEOUT)
            except (TimeoutError, ConnectionError, OSError) as e:
                kind, value = "nak", f"agent did not answer ({type(e).__name__})"
            finally:
                self.pending.pop(sid, None)
        finally:
            self.waiting_inbound -= 1
        if kind == "nak":
            self.stats["inbound_refused"] += 1
            wire.reset(w)
            done("reset", error=str(value))
            return
        br, bw = value
        self.stats["inbound"] += 1
        up, down, clean = await wire.splice(r, w, br, bw)
        done("ok" if clean else "reset", up, down)

    # ------------------------------------------------------------------ bridge port

    def on_conn(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.tasks.spawn(self._conn(r, w))

    async def _conn(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            line = await wire.read_line(r, 10)
        except (TimeoutError, WireError, OSError):
            wire.reset(w)
            return
        if line.startswith((b"GET ", b"HEAD ")):
            await self.health(line, r, w)
            return
        try:
            req = wire.parse_request(line)
            if self.cfg.token and req.get("token") != self.cfg.token:
                raise WireError("auth", "wrong or missing token for this dev bridge server")
            op = req["op"]
            if op == "ctrl":
                await self.on_ctrl(req, r, w)
            elif op == "tcp":
                await self.on_tcp(req, r, w)
            elif op == "udp":
                await self.on_udp(req, r, w)
            elif op == "resolve":
                await self.on_resolve(req, w)
            elif op == "back":
                fut = self.pending.get(int(req.get("id", 0)))
                if fut is None or fut.done():
                    raise WireError("bad_request", "unknown inbound stream")
                w.write(wire.ok_line())
                await w.drain()
                fut.set_result(("ok", (r, w)))
            else:
                raise WireError("bad_request", f"unknown op {op!r}")
        except WireError as e:
            if e.code == "version":
                log("refused", peer=_peer(w), reason=e.message)
            with contextlib.suppress(OSError):
                w.write(wire.err_line(e.code, e.message))
                await w.drain()
            wire.close(w)
        except (OSError, asyncio.IncompleteReadError, ValueError, TypeError, KeyError):
            wire.reset(w)

    async def health(self, line: bytes, r: asyncio.StreamReader,
                     w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)
        path = line.split()[1].decode("latin-1") if len(line.split()) > 1 else "/"
        if path.split("?")[0] in ("/healthz", "/readyz", "/"):
            body = json.dumps(self.status()).encode()
            status = "200 OK"
        else:
            body, status = b'{"error": "not found"}', "404 Not Found"
        head = (f"HTTP/1.0 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode()
        with contextlib.suppress(OSError):
            w.write(head + (b"" if line.startswith(b"HEAD") else body))
            await w.drain()
        wire.close(w)

    def status(self) -> dict[str, Any]:
        return {"status": "ok", "protocol": wire.PROTOCOL_VERSION, "mockyard": __version__,
                "agent": ({"identity": self.agent.ident, "since": self.agent.since}
                          if self.agent else None),
                "listening": sorted(self.listeners), "uptime_s": round(time.monotonic()
                                                                       - self.started, 1),
                "stats": self.stats}

    # ------------------------------------------------------------------ outbound

    async def _target(self, host: str, port: int) -> list[tuple[str, int]]:
        if host == "@dns":
            return [self.resolver.dns_server()]
        return [(ip, port) for ip in await self.resolver.resolve(host)]

    def _route(self, ip: str, port: int) -> tuple[str, int]:
        mapped = self.cfg.address_map.get((ip, port))
        if mapped:
            return mapped
        if self.cfg.refuse_unmapped:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
            if not addr.is_loopback:
                raise WireError("refused", f"connection refused ({wire.fmt_hostport(ip, port)} "
                                           f"is not mapped)")
        return ip, port

    async def _dial(self, targets: Iterable[tuple[str, int]]
                    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, str]:
        last: WireError | None = None
        for ip, port in targets:
            try:
                host, p = self._route(ip, port)
                tr, tw = await asyncio.wait_for(asyncio.open_connection(host, p), CONNECT_TIMEOUT)
                wire.tune(tw)
                return tr, tw, wire.fmt_hostport(ip, port)
            except WireError as e:
                last = e
            except ConnectionRefusedError as e:
                last = WireError("refused", f"{wire.fmt_hostport(ip, port)}: {e.strerror or e}")
            except TimeoutError:
                last = WireError("timeout", f"{wire.fmt_hostport(ip, port)}: connect timed out "
                                            f"after {CONNECT_TIMEOUT:g}s")
            except OSError as e:
                last = WireError("unreachable", f"{wire.fmt_hostport(ip, port)}: "
                                                f"{e.strerror or e}")
        raise last or WireError("unreachable", "no address")

    async def on_resolve(self, req: dict[str, Any], w: asyncio.StreamWriter) -> None:
        addrs = await self.resolver.resolve(str(req["host"]))
        w.write(wire.ok_line(addresses=addrs))
        await w.drain()
        wire.close(w)

    async def on_tcp(self, req: dict[str, Any], r: asyncio.StreamReader,
                     w: asyncio.StreamWriter) -> None:
        host, port = str(req["host"]), int(req["port"])
        start = time.monotonic()
        dest = wire.fmt_hostport(host, port)
        peer = _peer(w)
        wire.tune(w)
        try:
            tr, tw, address = await self._dial(await self._target(host, port))
        except WireError as e:
            log("stream", direction="outbound", proto="tcp", peer=peer, dest=dest,
                duration_ms=round((time.monotonic() - start) * 1e3), result=e.code,
                error=e.message)
            raise
        w.write(wire.ok_line(address=address))
        await w.drain()
        self.stats["outbound_tcp"] += 1
        up, down, clean = await wire.splice(r, w, tr, tw)
        log("stream", direction="outbound", proto="tcp", peer=peer, dest=dest, address=address,
            bytes_out=up, bytes_in=down, duration_ms=round((time.monotonic() - start) * 1e3),
            result="ok" if clean else "reset")

    async def on_udp(self, req: dict[str, Any], r: asyncio.StreamReader,
                     w: asyncio.StreamWriter) -> None:
        host, port = str(req["host"]), int(req["port"])
        start = time.monotonic()
        dest = wire.fmt_hostport(host, port)
        peer = _peer(w)
        targets = await self._target(host, port)
        ip, p = targets[0]
        address = wire.fmt_hostport(ip, p)
        try:
            dst = self._route(ip, p)
        except WireError as e:
            log("stream", direction="outbound", proto="udp", peer=peer, dest=dest,
                result=e.code, error=e.message, duration_ms=0)
            raise
        counts = {"out": 0, "in": 0, "bytes_out": 0, "bytes_in": 0}
        last = [time.monotonic()]
        loop = asyncio.get_running_loop()

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: Any) -> None:
                last[0] = time.monotonic()
                counts["in"] += 1
                counts["bytes_in"] += len(data)
                if not w.is_closing():
                    w.write(wire.frame(data))

            def error_received(self, exc: Exception) -> None:
                pass  # ICMP unreachable etc.: UDP gives no delivery guarantee anyway

        family = socket.AF_INET6 if ":" in dst[0] else socket.AF_INET
        try:
            tr, _ = await loop.create_datagram_endpoint(Proto, remote_addr=dst, family=family)
        except OSError as e:
            raise WireError("unreachable", f"{address}: {e.strerror or e}") from None
        w.write(wire.ok_line(address=address))
        await w.drain()
        self.stats["outbound_udp"] += 1

        async def idle_watch() -> None:
            while True:
                await asyncio.sleep(min(self.cfg.udp_idle, 5))
                if time.monotonic() - last[0] > self.cfg.udp_idle:
                    wire.close(w)
                    return

        watcher = self.tasks.spawn(idle_watch())
        result = "ok"
        try:
            while True:
                data = await wire.read_frame(r)
                last[0] = time.monotonic()
                counts["out"] += 1
                counts["bytes_out"] += len(data)
                tr.sendto(data)
        except asyncio.IncompleteReadError:
            pass
        except (ConnectionError, OSError):
            result = "reset"
        finally:
            watcher.cancel()
            tr.close()
            wire.close(w)
            log("stream", direction="outbound", proto="udp", peer=peer, dest=dest,
                address=address, datagrams_out=counts["out"], datagrams_in=counts["in"],
                bytes_out=counts["bytes_out"], bytes_in=counts["bytes_in"],
                duration_ms=round((time.monotonic() - start) * 1e3), result=result)

    # ------------------------------------------------------------------ control

    async def on_ctrl(self, req: dict[str, Any], r: asyncio.StreamReader,
                      w: asyncio.StreamWriter) -> None:
        ident = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        current = self.agent
        if current is not None and current.id != str(ident.get("id", "")):
            raise WireError("busy", f"another agent is connected to this dev bridge server: "
                                    f"{current.describe()}; stop it first (a vanished agent is "
                                    f"dropped after {3 * self.cfg.heartbeat:g}s without "
                                    f"heartbeats)")
        if current is not None:
            log("agent_replaced", previous=current.ident)
            wire.reset(current.writer)
        conn = AgentConn(ident, r, w, _now(), time.monotonic())
        self.agent = conn
        w.write(wire.ok_line(protocol=wire.PROTOCOL_VERSION, mockyard=__version__,
                             heartbeat=self.cfg.heartbeat, listening=sorted(self.listeners)))
        await w.drain()
        self.agent_ready.set()
        log("agent_connected", agent=ident, peer=_peer(w))
        pinger = self.tasks.spawn(self._ping(conn))
        reason = "closed"
        try:
            while True:
                line = await wire.read_line(r)
                if not line:
                    break
                conn.last_seen = time.monotonic()
                msg = wire.parse_msg(line)
                if msg is None:
                    continue
                t = msg["type"]
                if t == "nak":
                    fut = self.pending.get(int(msg.get("id", 0)))
                    if fut and not fut.done():
                        fut.set_result(("nak", str(msg.get("reason", "refused by the agent"))))
                elif t == "listen":
                    for port in msg.get("ports", []):
                        err = await self.listen_inbound(int(port))
                        w.write(wire.msg_line("listen_result", port=int(port), ok=err is None,
                                              error=err))
                    await w.drain()
        except (ConnectionError, OSError, WireError) as e:
            reason = f"{type(e).__name__}: {e}"
        finally:
            pinger.cancel()
            if self.agent is conn:
                self.agent = None
                self.agent_ready.clear()
                log("agent_disconnected", agent=ident, reason=reason)

    async def _ping(self, conn: AgentConn) -> None:
        hb = self.cfg.heartbeat
        while True:
            await asyncio.sleep(hb)
            if time.monotonic() - conn.last_seen > 3 * hb:
                log("agent_timeout", agent=conn.ident, silent_s=round(time.monotonic()
                                                                     - conn.last_seen, 1))
                wire.reset(conn.writer)
                return
            try:
                conn.writer.write(wire.msg_line("ping"))
                await conn.writer.drain()
            except (ConnectionError, OSError):
                return


# ----------------------------------------------------------------------------------- CLI


def _parse_map(items: list[str]) -> dict[tuple[str, int], tuple[str, int]]:
    out = {}
    for item in items:
        src, sep, dst = item.partition("=")
        if not sep:
            raise ValueError(f"invalid --map-address {item!r}: expected IP:PORT=HOST:PORT")
        out[wire.parse_hostport(src, "--map-address source")] = wire.parse_hostport(
            dst, "--map-address target")
    return out


def _parse_hosts(path: str) -> dict[str, list[str]]:
    hosts: dict[str, list[str]] = {}
    with open(path) as f:
        for line in f:
            parts = line.split("#", 1)[0].split()
            if len(parts) < 2:
                continue
            for name in parts[1:]:
                hosts.setdefault(name.lower().rstrip("."), []).append(parts[0])
    return hosts


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m mockyard.devbridge.server",
        description="Dev-bridge server: relays a laptop agent's connections from where it runs "
                    "and hands the Service's inbound connections to the agent.")
    ap.add_argument("--host", default="0.0.0.0", help="address for the agent port")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"agent port, also serves GET /healthz (default {DEFAULT_PORT}; "
                         "0 picks one)")
    ap.add_argument("--listen", type=int, action="append", default=[], metavar="PORT",
                    help="Service target port to listen on for inbound calls (repeatable); the "
                         "agent can add more")
    ap.add_argument("--listen-host", default="0.0.0.0")
    ap.add_argument("--token", default=os.environ.get("MOCKYARD_DEVBRIDGE_TOKEN") or None,
                    help="shared secret agents must present (default: $MOCKYARD_DEVBRIDGE_TOKEN)")
    ap.add_argument("--grace", type=float, default=DEFAULT_GRACE,
                    help="seconds an inbound call waits for an absent agent before it is reset")
    ap.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT)
    ap.add_argument("--udp-idle", type=float, default=DEFAULT_UDP_IDLE)
    emu = ap.add_argument_group("emulation (tests and local experiments only)")
    emu.add_argument("--hosts", help="hosts-format file used instead of getaddrinfo")
    emu.add_argument("--search", default="", help="comma-separated search list for --hosts")
    emu.add_argument("--ndots", type=int, default=1)
    emu.add_argument("--map-address", action="append", default=[], metavar="IP:PORT=HOST:PORT",
                     help="dial HOST:PORT whenever IP:PORT is the destination (TCP and UDP)")
    emu.add_argument("--refuse-unmapped", action="store_true",
                     help="refuse non-loopback destinations that --map-address does not cover")
    emu.add_argument("--dns-upstream", metavar="HOST:PORT",
                     help="DNS server for @dns instead of the first resolv.conf nameserver")
    return ap


def config_from_args(argv: list[str] | None = None) -> ServerConfig:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        return ServerConfig(
            host=a.host, port=a.port, listen_host=a.listen_host, listen_ports=a.listen,
            token=a.token, grace=a.grace, heartbeat=a.heartbeat, udp_idle=a.udp_idle,
            hosts=_parse_hosts(a.hosts) if a.hosts else None,
            search=[s for s in a.search.split(",") if s], ndots=a.ndots,
            address_map=_parse_map(a.map_address), refuse_unmapped=a.refuse_unmapped,
            dns_upstream=wire.parse_hostport(a.dns_upstream, "--dns-upstream")
            if a.dns_upstream else None)
    except (ValueError, OSError) as e:
        ap.error(str(e))
        raise  # unreachable


async def serve(cfg: ServerConfig) -> None:
    server = Server(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    await server.start()
    try:
        await stop.wait()
    finally:
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    cfg = config_from_args(argv)
    try:
        asyncio.run(serve(cfg))
    except KeyboardInterrupt:
        pass
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
