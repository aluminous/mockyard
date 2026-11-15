"""dev-bridge CLIENT AGENT (in the product: what `mockyard dev` runs on the laptop).

  python bridge_agent.py --server 127.0.0.1:P --proxy-port Q [--map SVC=APP ...] [--auto-map]
                         [--remote-cidr 10.96.0.0/16 ...] [--udp-idle 60] [--local-grace 2]

One local port (--proxy-port) speaks, detected by the first byte:
  * SOCKS5 (CONNECT with domain/IPv4/IPv6 addresses, UDP ASSOCIATE; no BIND, no auth)
  * HTTP proxy (CONNECT, absolute-URI requests)
  * the preload API: GET /_mockyard/<call>?... -> JSON
Forwarders (one local TCP or UDP port per remote destination) are allocated on demand for the
Python preload. Inbound streams announced on the control connection are dialled to
127.0.0.1:<app port>.
"""
import argparse
import asyncio
import ipaddress
import itertools
import json
import os
import socket
import struct
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
from wire import frame, is_ip, read_frame, reset, spawn, splice  # noqa: E402


def log(*a):
    print(f"[agent {time.strftime('%H:%M:%S')}]", *a, file=sys.stderr, flush=True)


def laptop_nameservers():
    out = []
    try:
        for line in open("/etc/resolv.conf"):
            p = line.split()
            if len(p) >= 2 and p[0] == "nameserver":
                out.append(p[1].split("%")[0])
    except OSError:
        pass
    return out


class Agent:
    def __init__(self, a):
        h, p = a.server.rsplit(":", 1)
        self.server = (h, int(p))
        self.token = a.token
        self.map = {}
        for m in a.map:
            s, ap = m.split("=")
            self.map[int(s)] = int(ap)
        self.auto_map = a.auto_map
        self.remote_cidrs = [ipaddress.ip_network(c) for c in a.remote_cidr]
        self.udp_idle = a.udp_idle
        self.local_grace = a.local_grace
        self.pod_resolv = {}
        self.connected = asyncio.Event()
        self.ctrl_w = None
        self.resolve_cache = {}
        self.remote_ips = set()
        self.tcp_fwd = {}
        self.udp_fwd = {}
        self.dns_stub = None
        self.listens = []
        self.events = []
        self.stats = {"tcp_streams": 0, "udp_assoc_open": 0, "udp_assoc_closed": 0,
                      "inbound": 0, "inbound_nak": 0, "reconnects": 0}

    # ---------- server connections ----------
    async def open(self, op, *args, timeout=15):
        r, w = await asyncio.wait_for(asyncio.open_connection(*self.server), timeout)
        sock = w.get_extra_info("socket")
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        w.write(f"{self.token} {op} {' '.join(map(str, args))}\n".encode())
        await w.drain()
        return r, w

    async def stream(self, kind, host, port):
        """-> (reader, writer) of an established relay stream, or raises OSError-like with code."""
        r, w = await self.open(kind, host, port)
        line = (await asyncio.wait_for(r.readline(), 15)).decode().strip()
        if not line.startswith("OK"):
            w.close()
            raise RelayError(line)
        return r, w

    async def resolve(self, host):
        c = self.resolve_cache.get(host)
        if c and c[1] > time.monotonic():
            return c[0]
        r, w = await self.open("RESOLVE", host)
        line = (await r.readline()).decode().strip()
        w.close()
        if line.startswith("OK "):
            addrs = line[3:].split(",")
            self.remote_ips.update(addrs)
            self.resolve_cache[host] = (addrs, time.monotonic() + 30)
            return addrs
        self.resolve_cache[host] = (None, time.monotonic() + 5)
        return None

    # ---------- control connection ----------
    async def control_loop(self):
        delay = 0.2
        first = True
        while True:
            try:
                r, w = await self.open("CTRL", f"pid{os.getpid()}", timeout=5)
                line = (await asyncio.wait_for(r.readline(), 5)).decode()
                if not line.startswith("OK"):
                    raise RelayError(line)
                cfg = json.loads(line[3:])
                self.pod_resolv = cfg["resolv"]
                self.ctrl_w = w
                self.connected.set()
                if not first:
                    self.stats["reconnects"] += 1
                first = False
                delay = 0.2
                log(f"connected to server {self.server}")
                for p in list(self.map):
                    w.write(f"LISTEN {p}\n".encode())
                while True:
                    try:
                        line = await asyncio.wait_for(r.readline(), 8)
                    except asyncio.TimeoutError:
                        raise ConnectionError("no PING from server for 8s")
                    if not line:
                        raise ConnectionError("server closed control connection")
                    p = line.decode().split()
                    if p[0] == "PING":
                        w.write(b"PONG\n")
                    elif p[0] == "IN":
                        spawn(self.on_inbound(int(p[1]), int(p[2])))
                    await w.drain()
            except (OSError, ConnectionError, asyncio.TimeoutError, RelayError) as e:
                if self.connected.is_set():
                    log(f"control connection lost: {e!r}; reconnecting")
                self.connected.clear()
                self.ctrl_w = None
                await asyncio.sleep(delay)
                delay = min(delay * 2, 3)

    async def on_inbound(self, sid, svc_port):
        app_port = self.map.get(svc_port, svc_port)
        deadline = time.monotonic() + self.local_grace
        while True:
            try:
                ar, aw = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", app_port), 5)
                break
            except (OSError, asyncio.TimeoutError) as e:
                if time.monotonic() >= deadline:
                    self.stats["inbound_nak"] += 1
                    msg = f"app not listening on 127.0.0.1:{app_port} ({getattr(e, 'strerror', None) or repr(e)})"
                    log(f"inbound {sid} for service port {svc_port}: {msg}")
                    if self.ctrl_w:
                        self.ctrl_w.write(f"NAK {sid} {msg}\n".encode())
                    return
                await asyncio.sleep(0.1)
        try:
            br, bw = await self.open("BACK", sid)
        except OSError:
            reset(aw)
            return
        self.stats["inbound"] += 1
        await splice(ar, aw, br, bw)

    # ---------- forwarders for the preload ----------
    def route_ip(self, ip, port):
        """Decide whether a connection to ip:port goes through the bridge. -> (host, port) or None"""
        try:
            a = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return None
        if a.is_loopback:
            return None
        if port == 53:
            if str(a) in self.laptop_dns:
                return ("@dns", 53)  # the laptop's resolver: answer with the pod's resolver
            return (str(a), 53)  # explicit DNS server: relay from the server side
        if str(a) in self.remote_ips or any(a in n for n in self.remote_cidrs):
            return (str(a), port)
        return None

    async def tcp_forwarder(self, host, port):
        key = (host, port)
        if key in self.tcp_fwd:
            return self.tcp_fwd[key]

        async def handle(r, w):
            self.stats["tcp_streams"] += 1
            try:
                br, bw = await self.stream("TCP", host, port)
            except (RelayError, OSError, asyncio.TimeoutError) as e:
                log(f"forward {host}:{port} failed: {e}")
                reset(w)  # the application sees ECONNRESET (its connect() already succeeded)
                return
            await splice(r, w, br, bw)

        lport = self.dns_stub if key == ("@dns", 53) and self.dns_stub else 0
        srv = await asyncio.start_server(handle, "127.0.0.1", lport, backlog=1024)
        p = srv.sockets[0].getsockname()[1]
        self.tcp_fwd[key] = p
        return p

    async def udp_forwarder(self, host, port, want_port=0):
        key = (host, port)
        if key in self.udp_fwd:
            return self.udp_fwd[key]
        agent = self
        loop = asyncio.get_running_loop()

        class Assoc:
            def __init__(self, src):
                self.src = src
                self.q = asyncio.Queue()
                self.last = time.monotonic()
                self.task = spawn(self.run())

            async def run(self):
                agent.stats["udp_assoc_open"] += 1
                try:
                    r, w = await agent.stream("UDP", host, port)
                except Exception as e:
                    log(f"udp {host}:{port} failed: {e}")
                    assocs.pop(self.src, None)
                    return

                async def down():
                    while True:
                        d = await read_frame(r)
                        self.last = time.monotonic()
                        proto.transport.sendto(d, self.src)

                dt = spawn(down())
                try:
                    while True:
                        d = await self.q.get()
                        w.write(frame(d))
                        await w.drain()
                except (asyncio.CancelledError, ConnectionError, OSError):
                    pass
                finally:
                    dt.cancel()
                    w.close()
                    agent.stats["udp_assoc_closed"] += 1

        assocs = {}

        class Proto(asyncio.DatagramProtocol):
            def connection_made(self, tr):
                self.transport = tr

            def datagram_received(self, data, src):
                a = assocs.get(src)
                if a is None:
                    a = assocs[src] = Assoc(src)
                a.last = time.monotonic()
                a.q.put_nowait(data)

        proto = Proto()
        await loop.create_datagram_endpoint(lambda: proto, local_addr=("127.0.0.1", want_port))
        p = proto.transport.get_extra_info("sockname")[1]

        async def janitor():
            while True:
                await asyncio.sleep(1)
                now = time.monotonic()
                for src, a in list(assocs.items()):
                    if now - a.last > agent.udp_idle:
                        a.task.cancel()
                        assocs.pop(src, None)

        spawn(janitor())
        self.udp_fwd[key] = p
        return p

    async def make_dns_stub(self):
        """One local port serving DNS on UDP and TCP (c-ares and others need both on one port)."""
        for _ in range(20):
            # find a port free for both protocols
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            cand = s.getsockname()[1]
            s.close()
            try:
                t = socket.socket()
                t.bind(("127.0.0.1", cand))
                t.close()
            except OSError:
                continue
            self.dns_stub = cand
            await self.udp_forwarder("@dns", 53, cand)
            await self.tcp_forwarder("@dns", 53)
            return cand
        raise RuntimeError("no port for the DNS stub")

    # ---------- local proxy port ----------
    async def on_local(self, r, w):
        try:
            first = await r.readexactly(1)
        except (asyncio.IncompleteReadError, ConnectionError):
            w.close()
            return
        try:
            if first == b"\x05":
                await self.socks(r, w)
            else:
                await self.http(first, r, w)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            w.close()

    async def socks(self, r, w):
        n = (await r.readexactly(1))[0]
        await r.readexactly(n)
        w.write(b"\x05\x00")
        ver, cmd, _, atyp = await r.readexactly(4)
        if atyp == 1:
            host = socket.inet_ntop(socket.AF_INET, await r.readexactly(4))
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, await r.readexactly(16))
        else:
            host = (await r.readexactly((await r.readexactly(1))[0])).decode()
        port = struct.unpack("!H", await r.readexactly(2))[0]
        if cmd == 3:
            return await self.socks_udp(r, w)
        if cmd != 1:
            w.write(b"\x05\x07\x00\x01" + b"\0" * 6)  # command not supported (BIND)
            w.close()
            return
        if is_ip(host):
            rt = self.route_ip(host, port)
            if rt:
                host, port = rt
        try:
            br, bw = await self.stream("TCP", host, port)
        except RelayError as e:
            code = {"nxdomain": 4, "refused": 5, "timeout": 6, "unreachable": 3}.get(e.code, 1)
            w.write(bytes([5, code, 0, 1]) + b"\0" * 6)
            await w.drain()
            w.close()
            return
        w.write(b"\x05\x00\x00\x01" + b"\0" * 6)
        self.stats["tcp_streams"] += 1
        await splice(r, w, br, bw)

    async def socks_udp(self, r, w):
        """UDP ASSOCIATE: a relay socket per association, one server association per destination."""
        loop = asyncio.get_running_loop()
        agent = self
        dests = {}
        client = {"addr": None}

        class Proto(asyncio.DatagramProtocol):
            def connection_made(self, tr):
                self.tr = tr

            def datagram_received(self, data, src):
                client["addr"] = src
                if data[2] != 0:
                    return  # fragments not supported
                atyp = data[3]
                if atyp == 1:
                    host, off = socket.inet_ntop(socket.AF_INET, data[4:8]), 8
                elif atyp == 4:
                    host, off = socket.inet_ntop(socket.AF_INET6, data[4:20]), 20
                else:
                    ln = data[4]
                    host, off = data[5:5 + ln].decode(), 5 + ln
                port = struct.unpack("!H", data[off:off + 2])[0]
                payload = data[off + 2:]
                key = (host, port, atyp, data[3:off + 2])
                if key not in dests:
                    dests[key] = asyncio.Queue()
                    spawn(assoc(key))
                dests[key].put_nowait(payload)

        async def assoc(key):
            host, port, _, hdr = key
            if is_ip(host):
                rt = agent.route_ip(host, port)
                if rt:
                    host, port = rt
            try:
                sr, sw = await agent.stream("UDP", host, port)
            except Exception:
                return

            async def down():
                while True:
                    d = await read_frame(sr)
                    proto.tr.sendto(b"\0\0\0" + hdr + d, client["addr"])

            dt = spawn(down())
            try:
                while True:
                    sw.write(frame(await dests[key].get()))
            finally:
                dt.cancel()
                sw.close()

        tr, proto = await loop.create_datagram_endpoint(Proto, local_addr=("127.0.0.1", 0))
        bport = tr.get_extra_info("sockname")[1]
        w.write(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", bport))
        await w.drain()
        await r.read()  # association lives as long as the TCP connection
        tr.close()
        w.close()

    async def http(self, first, r, w):
        head = first + await r.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, target, ver = lines[0].split(" ", 2)
        if method == "CONNECT":
            host, port = target.rsplit(":", 1)
            host, port = host.strip("[]"), int(port)
            if is_ip(host):
                rt = self.route_ip(host, port)
                if rt:
                    host, port = rt
            try:
                br, bw = await self.stream("TCP", host, port)
            except RelayError as e:
                st = "504 Gateway Timeout" if e.code == "timeout" else "502 Bad Gateway"
                body = f"mockyard dev bridge: {e}\n".encode()
                w.write(f"HTTP/1.1 {st}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
                await w.drain()
                w.close()
                return
            w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self.stats["tcp_streams"] += 1
            await splice(r, w, br, bw)
            return
        if target.startswith("/_mockyard/"):
            u = urllib.parse.urlsplit(target)
            q = dict(urllib.parse.parse_qsl(u.query))
            try:
                res = await self.api(u.path[len("/_mockyard/"):], q)
            except Exception as e:
                res = {"error": repr(e)}
            body = json.dumps(res).encode()
            w.write(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await w.drain()
            w.close()
            return
        if target.startswith("http://"):
            u = urllib.parse.urlsplit(target)
            host, port = u.hostname, u.port or 80
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            out = [f"{method} {path} {ver}"]
            for h in lines[1:]:
                if not h:
                    continue
                k = h.split(":", 1)[0].strip().lower()
                if k in ("proxy-connection", "connection", "keep-alive", "proxy-authorization"):
                    continue
                out.append(h)
            out.append("Connection: close")  # one request per proxied connection (PoC simplification)
            try:
                br, bw = await self.stream("TCP", host, port)
            except RelayError as e:
                body = f"mockyard dev bridge: {e}\n".encode()
                w.write(f"HTTP/1.1 502 Bad Gateway\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
                await w.drain()
                w.close()
                return
            bw.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
            self.stats["tcp_streams"] += 1
            await splice(r, w, br, bw)
            return
        w.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await w.drain()
        w.close()

    async def api(self, call, q):
        if call == "config":
            return {"laptop_dns": self.laptop_dns, "remote_cidrs": [str(n) for n in self.remote_cidrs],
                    "pod_resolv": self.pod_resolv, "dns_stub": self.dns_stub,
                    "connected": self.connected.is_set()}
        if call == "resolve":
            await asyncio.wait_for(self.connected.wait(), 10)
            return {"addrs": await self.resolve(q["host"])}
        if call == "route":
            rt = self.route_ip(q["ip"], int(q["port"]))
            if not rt:
                return {"route": None}
            if q.get("proto") == "udp":
                return {"route": list(rt), "port": await self.udp_forwarder(*rt)}
            return {"route": list(rt), "port": await self.tcp_forwarder(*rt)}
        if call == "listen":
            ev = {"port": int(q["port"]), "host": q.get("host"), "pid": q.get("pid"), "how": q.get("how")}
            self.listens.append(ev)
            await self.on_listen(ev)
            return {"ok": True}
        if call == "event":
            self.events.append(q)
            log(f"preload event: {q.get('msg')}")
            return {"ok": True}
        if call == "stats":
            return {"stats": self.stats, "listens": self.listens, "events": self.events, "map": self.map,
                    "udp_assocs": self.stats["udp_assoc_open"] - self.stats["udp_assoc_closed"]}
        return {"error": f"unknown call {call}"}

    async def on_listen(self, ev):
        port = ev["port"]
        if port in self.map.values():
            return
        if self.auto_map:
            # the service ports whose configured app port has nothing listening
            unmatched = [s for s, a in self.map.items() if not any(x["port"] == a for x in self.listens)]
            if len(unmatched) == 1:
                s = unmatched[0]
                log(f"WARNING: the Service targets port {self.map[s]} but the process listens on {port}; "
                    f"relaying service port {s} to {port}")
                self.map[s] = port
                return
            if not self.map:
                self.map[port] = port
                if self.ctrl_w:
                    self.ctrl_w.write(f"LISTEN {port}\n".encode())
                log(f"process listens on {port}: asked the server to listen on {port}")
                return
        log(f"note: process listens on {port}, which no Service port targets")

    async def main(self, proxy_port):
        self.laptop_dns = laptop_nameservers()
        spawn(self.control_loop())
        await self.make_dns_stub()
        srv = await asyncio.start_server(self.on_local, "127.0.0.1", proxy_port, backlog=1024)
        log(f"proxy/API on 127.0.0.1:{proxy_port}, DNS stub on 127.0.0.1:{self.dns_stub} (udp+tcp), "
            f"laptop resolvers {self.laptop_dns}")
        async with srv:
            await srv.serve_forever()


class RelayError(Exception):
    def __init__(self, line):
        super().__init__(line)
        p = line.split()
        self.code = p[1] if len(p) > 1 else "error"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--token", default="devtoken")
    ap.add_argument("--proxy-port", type=int, required=True)
    ap.add_argument("--map", nargs="*", default=[])
    ap.add_argument("--auto-map", action="store_true")
    ap.add_argument("--remote-cidr", nargs="*", default=[])
    ap.add_argument("--udp-idle", type=float, default=60)
    ap.add_argument("--local-grace", type=float, default=2)
    a = ap.parse_args()
    try:
        asyncio.run(Agent(a).main(a.proxy_port))
    except KeyboardInterrupt:
        pass
