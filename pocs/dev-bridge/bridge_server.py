"""dev-bridge SERVER (in the product: a pod that takes over the Service; here a local process).

  python bridge_server.py --port P --token T [--inbound 18080 ...] [--grace 10]
                          [--fake-cluster fake.json]

--fake-cluster replaces "where the server runs" for the PoC: a resolver that queries the fake
cluster DNS with the pod's search list/ndots (instead of libc getaddrinfo), and a table that maps
fake cluster addresses (10.96.x.y:port) to the local ports of the fake targets (instead of the
cluster network). Everything else is what the product server would do.
"""
import argparse
import asyncio
import itertools
import json
import os
import socket
import sys
import time

sys.path.insert(0, __import__("os").path.dirname(__file__))
from wire import (dns_build_query, dns_parse_response, frame, is_ip, read_frame, reset,  # noqa: E402
                  spawn, splice)


def log(*a):
    print(f"[server {time.strftime('%H:%M:%S')}]", *a, file=sys.stderr, flush=True)


class Resolver:
    """Server-side name resolution. Product: loop.getaddrinfo (pod libc + resolv.conf).
    Fake: a stub resolver applying search/ndots against the fake cluster DNS."""

    def __init__(self, fake):
        self.fake = fake
        if fake:
            self.ns = tuple(fake["dns_local"])
            self.search = fake["resolv"]["search"]
            self.ndots = fake["resolv"]["ndots"]

    def pod_resolv(self):
        if self.fake:
            return self.fake["resolv"]
        conf = {"nameservers": [], "search": [], "ndots": 1}
        try:
            for line in open("/etc/resolv.conf"):
                p = line.split()
                if not p:
                    continue
                if p[0] == "nameserver":
                    conf["nameservers"].append(p[1])
                elif p[0] == "search":
                    conf["search"] = p[1:]
                elif p[0] == "options":
                    for o in p[1:]:
                        if o.startswith("ndots:"):
                            conf["ndots"] = int(o[6:])
        except OSError:
            pass
        return conf

    def dns_addr(self):
        if self.fake:
            return tuple(self.fake["dns_cluster_ip"]), True
        ns = self.pod_resolv()["nameservers"]
        return (ns[0] if ns else "127.0.0.53", 53), False

    async def resolve(self, host):
        if is_ip(host):
            return [host]
        if not self.fake:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            return list(dict.fromkeys(i[4][0] for i in infos))
        names = []
        absolute = host.endswith(".")
        h = host.rstrip(".")
        if absolute:
            names = [h]
        elif h.count(".") >= self.ndots:
            names = [h] + [f"{h}.{d}" for d in self.search]
        else:
            names = [f"{h}.{d}" for d in self.search] + [h]
        for n in names:
            addrs = []
            for qtype in (1, 28):
                rcode, ans = await self._query(n, qtype)
                addrs += [a for t, a in ans if t == qtype]
            if addrs:
                return addrs
        raise LookupError(f"nxdomain {host}")

    async def _query(self, name, qtype):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        class P(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if not fut.done():
                    fut.set_result(data)

        tr, _ = await loop.create_datagram_endpoint(P, remote_addr=self.ns)
        try:
            tr.sendto(dns_build_query(4242, name, qtype))
            data = await asyncio.wait_for(fut, 3)
        finally:
            tr.close()
        rcode, tc, ans = dns_parse_response(data)
        if tc:  # retry over TCP
            r, w = await asyncio.open_connection(*self.ns)
            q = dns_build_query(4243, name, qtype)
            w.write(len(q).to_bytes(2, "big") + q)
            n = int.from_bytes(await r.readexactly(2), "big")
            rcode, tc, ans = dns_parse_response(await r.readexactly(n))
            w.close()
        return rcode, ans


class Server:
    def __init__(self, args):
        self.token = args.token
        self.grace = args.grace
        self.fake = json.load(open(args.fake_cluster)) if args.fake_cluster else None
        self.resolver = Resolver(self.fake)
        self.ctrl = None  # (reader, writer)
        self.ctrl_ready = asyncio.Event()
        self.pending = {}
        self.ids = itertools.count(1)
        self.listeners = {}
        self.inbound_ports = args.inbound
        # PoC only: server and app share one host here, so a port the app holds is offset on the server
        self.port_offset = args.port_offset

    # fake cluster network: (proto, ip, port) -> local address
    def route(self, proto, ip, port):
        if not self.fake:
            return ip, port
        key = f"{ip}:{port}"
        m = self.fake[proto].get(key)
        if m:
            h, p = m.rsplit(":", 1)
            return h, int(p)
        if any(ip.startswith(pfx) for pfx in self.fake["fake_prefixes"]):
            return None  # fake address with nothing behind it: behaves like a refused port
        return ip, port

    async def target(self, host, port):
        """-> (ip, port) after server-side resolution; raises LookupError."""
        if host == "@dns":
            (ip, p), _ = self.resolver.dns_addr()
            return ip, p
        ip = host if is_ip(host) else (await self.resolver.resolve(host))[0]
        return ip, port

    async def listen_inbound(self, port):
        if port in self.listeners:
            return
        try:
            srv = await asyncio.start_server(lambda r, w: self.on_inbound(port, r, w), "127.0.0.1",
                                             port + self.port_offset, backlog=1024)
        except OSError as e:
            log(f"cannot listen on {port + self.port_offset}: {e}")
            return
        self.listeners[port] = srv
        log(f"listening for inbound on {port + self.port_offset} (service port {port})")

    async def on_inbound(self, svc_port, r, w):
        try:
            await asyncio.wait_for(self.ctrl_ready.wait(), self.grace)
        except asyncio.TimeoutError:
            log(f"inbound on {svc_port}: no agent within {self.grace}s, resetting")
            reset(w)
            return
        sid = next(self.ids)
        fut = asyncio.get_running_loop().create_future()
        self.pending[sid] = fut
        try:
            self.ctrl[1].write(f"IN {sid} {svc_port}\n".encode())
            await self.ctrl[1].drain()
            res = await asyncio.wait_for(fut, 60)
        except (asyncio.TimeoutError, ConnectionError, OSError, TypeError) as e:
            res = ("NAK", repr(e))
        finally:
            self.pending.pop(sid, None)
        if res[0] == "NAK":
            log(f"inbound {sid} on {svc_port}: agent refused ({res[1]}), resetting caller")
            reset(w)
            return
        br, bw = res[1]
        await splice(r, w, br, bw)

    async def on_conn(self, r, w):
        try:
            line = (await asyncio.wait_for(r.readline(), 10)).decode().split()
        except Exception:
            reset(w)
            return
        if len(line) < 2 or line[0] != self.token:
            reset(w)
            return
        op, args = line[1], line[2:]
        try:
            if op == "CTRL":
                await self.on_ctrl(r, w, args)
            elif op == "TCP":
                await self.on_tcp(r, w, args[0], int(args[1]))
            elif op == "UDP":
                await self.on_udp(r, w, args[0], int(args[1]))
            elif op == "RESOLVE":
                try:
                    addrs = await self.resolver.resolve(args[0])
                    w.write(f"OK {','.join(addrs)}\n".encode())
                except Exception as e:
                    w.write(f"ERR nxdomain {e}\n".encode())
                await w.drain()
                w.close()
            elif op == "BACK":
                fut = self.pending.get(int(args[0]))
                if fut and not fut.done():
                    fut.set_result(("OK", (r, w)))
                else:
                    reset(w)
        except (ConnectionError, OSError):
            pass

    async def on_tcp(self, r, w, host, port):
        try:
            ip, port = await self.target(host, port)
        except Exception as e:
            w.write(f"ERR nxdomain {e}\n".encode())
            await w.drain()
            w.close()
            return
        dst = self.route("tcp", ip, port)
        try:
            if dst is None:
                raise ConnectionRefusedError("refused (fake cluster)")
            tr, tw = await asyncio.wait_for(asyncio.open_connection(*dst), 10)
        except ConnectionRefusedError as e:
            w.write(f"ERR refused {e}\n".encode())
            await w.drain()
            w.close()
            return
        except asyncio.TimeoutError:
            w.write(b"ERR timeout connect timed out\n")
            await w.drain()
            w.close()
            return
        except OSError as e:
            w.write(f"ERR unreachable {e}\n".encode())
            await w.drain()
            w.close()
            return
        w.write(f"OK {ip}\n".encode())
        await w.drain()
        await splice(r, w, tr, tw)

    async def on_udp(self, r, w, host, port):
        try:
            ip, port = await self.target(host, port)
        except Exception as e:
            w.write(f"ERR nxdomain {e}\n".encode())
            await w.drain()
            w.close()
            return
        dst = self.route("udp", ip, port)
        if dst is None:
            w.write(b"ERR refused no udp listener (fake cluster)\n")
            await w.drain()
            w.close()
            return
        loop = asyncio.get_running_loop()

        class P(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                w.write(frame(data))

            def error_received(self, exc):
                pass

        tr, _ = await loop.create_datagram_endpoint(P, remote_addr=dst)
        w.write(f"OK {ip}\n".encode())
        try:
            while True:
                tr.sendto(await read_frame(r))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            tr.close()
            w.close()

    async def on_ctrl(self, r, w, args):
        if self.ctrl:
            log("new agent replaces the previous control connection")
            reset(self.ctrl[1])
        self.ctrl = (r, w)
        self.ctrl_ready.set()
        cfg = {"resolv": self.resolver.pod_resolv(), "inbound": sorted(self.listeners)}
        w.write(f"OK {json.dumps(cfg)}\n".encode())
        await w.drain()
        log(f"agent {args[0] if args else '?'} connected")
        last_pong = time.monotonic()

        async def pinger():
            while True:
                await asyncio.sleep(2)
                w.write(b"PING\n")
                await w.drain()
                if time.monotonic() - last_pong > 8:
                    log("agent missed heartbeats")
                    reset(w)
                    return

        pt = spawn(pinger())
        try:
            while True:
                line = await r.readline()
                if not line:
                    break
                p = line.decode().split()
                if not p:
                    continue
                if p[0] == "PONG":
                    last_pong = time.monotonic()
                elif p[0] == "NAK":
                    fut = self.pending.get(int(p[1]))
                    if fut and not fut.done():
                        fut.set_result(("NAK", " ".join(p[2:])))
                elif p[0] == "LISTEN":
                    await self.listen_inbound(int(p[1]))
        except (ConnectionError, OSError):
            pass
        finally:
            pt.cancel()
            if self.ctrl and self.ctrl[1] is w:
                self.ctrl = None
                self.ctrl_ready.clear()
                log("agent disconnected")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--token", default="devtoken")
    ap.add_argument("--inbound", type=int, nargs="*", default=[])
    ap.add_argument("--grace", type=float, default=10.0)
    ap.add_argument("--fake-cluster")
    ap.add_argument("--port-offset", type=int, default=0)
    args = ap.parse_args()
    s = Server(args)
    for p in args.inbound:
        await s.listen_inbound(p)
    srv = await asyncio.start_server(s.on_conn, "127.0.0.1", args.port, backlog=1024)
    log(f"bridge server on 127.0.0.1:{args.port}")
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
