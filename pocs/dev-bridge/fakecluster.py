"""The fake "cluster side": targets that exist only behind the bridge server.

  python fakecluster.py ports.json

ports.json: {"dns1":..,"dns2":..,"catalog":..,"gate":..,"ghes":..,"targeta":..,"echo":..,
             "eofsha":..,"udpecho":..,"certdir":".."}

* dns1 = the cluster DNS (10.96.0.10), UDP+TCP: A/AAAA/SRV/TXT, NXDOMAIN, and big.corp.test whose
  UDP answer is always truncated (TC) so resolvers must retry over TCP.
* dns2 = a "corporate" DNS (10.97.0.53) with a different zone, to prove explicit-server relaying.
* HTTP services catalog/gate/ghes; HTTPS target-a (cert for the cluster names, signed by the test CA)
  with a minimal Kubernetes API (/version, /api/v1/namespaces/default/pods).
* raw TCP echo, TCP "read to EOF then answer len+sha" (half-close), UDP echo.
"""
import asyncio
import hashlib
import http.server
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse

CLUSTER_ZONE = {
    ("catalog.corp.test", 1): ["10.96.0.11"],
    ("catalog.corp.test", 16): ["mockyard=catalog"],
    ("_http._tcp.catalog.corp.test", 33): [(0, 5, 80, "catalog.corp.test")],
    ("gate.default.svc.cluster.local", 1): ["10.96.0.12"],
    ("ghes.acme.test", 1): ["10.96.0.13"],
    ("target-a-control-plane", 1): ["10.96.0.14"],
    ("echo.default.svc.cluster.local", 1): ["10.96.0.15"],
    ("echo.default.svc.cluster.local", 28): ["fd00:96::15"],
    ("grpc.corp.test", 1): ["10.96.0.16"],
    ("kubernetes.default.svc.cluster.local", 1): ["10.96.0.1"],
    ("big.corp.test", 1): [f"10.96.1.{i}" for i in range(1, 41)],
}
CORP_ZONE = {
    ("only-corp.example.test", 1): ["10.96.0.11"],
    ("catalog.corp.test", 1): ["10.97.9.9"],
}
ALWAYS_TRUNCATE = {"big.corp.test"}
QUERY_LOG = []


def enc_name(name):
    out = b""
    for label in name.rstrip(".").split("."):
        if label:
            out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def dns_answer(zone, q, udp):
    qid, flags = struct.unpack("!HH", q[:4])
    off = 12
    labels = []
    while q[off]:
        n = q[off]
        labels.append(q[off + 1:off + 1 + n].decode().lower())
        off += 1 + n
    qtype, qclass = struct.unpack("!HH", q[off + 1:off + 5])
    question = q[12:off + 5]
    name = ".".join(labels)
    QUERY_LOG.append((name, qtype, "udp" if udp else "tcp"))
    names = {n for n, _ in zone}
    recs = zone.get((name, qtype))
    rcode = 0 if (recs or name in names) else 3
    ans = b""
    count = 0
    for r in recs or []:
        if qtype == 1:
            rd = socket.inet_aton(r)
        elif qtype == 28:
            rd = socket.inet_pton(socket.AF_INET6, r)
        elif qtype == 16:
            rd = bytes([len(r)]) + r.encode()
        elif qtype == 33:
            rd = struct.pack("!HHH", *r[:3]) + enc_name(r[3])
        ans += b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, 30, len(rd)) + rd
        count += 1
    tc = 0
    if udp and name in ALWAYS_TRUNCATE:
        tc, ans, count = 0x0200, b"", 0
    rflags = 0x8000 | 0x0400 | (flags & 0x0100) | 0x0080 | tc | rcode
    return struct.pack("!HHHHHH", qid, rflags, 1, count, 0, 0) + question + ans


async def serve_dns(zone, port):
    loop = asyncio.get_running_loop()

    class U(asyncio.DatagramProtocol):
        def connection_made(self, tr):
            self.tr = tr

        def datagram_received(self, data, addr):
            try:
                self.tr.sendto(dns_answer(zone, data, True), addr)
            except Exception as e:
                print("dns error", e, file=sys.stderr)

    await loop.create_datagram_endpoint(U, local_addr=("127.0.0.1", port))

    async def tcp(r, w):
        try:
            while True:
                n = struct.unpack("!H", await r.readexactly(2))[0]
                a = dns_answer(zone, await r.readexactly(n), False)
                w.write(struct.pack("!H", len(a)) + a)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            w.close()

    return await asyncio.start_server(tcp, "127.0.0.1", port)


PATTERN = hashlib.sha256(b"mockyard").digest() * 2048  # 64 KiB deterministic block


def make_handler(service):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/bytes":
                n = int(q["n"])
                self.send_response(200)
                self.send_header("Content-Length", str(n))
                self.end_headers()
                while n > 0:
                    chunk = PATTERN[:min(n, len(PATTERN))]
                    self.wfile.write(chunk)
                    n -= len(chunk)
                return
            if u.path == "/stall":
                time.sleep(float(q.get("s", 1)))
            if service == "target-a":
                if self.headers.get("Authorization") != "Bearer test-token":
                    return self.reply({"kind": "Status", "code": 401, "message": "Unauthorized"}, 401)
                if u.path.rstrip("/") == "/version":
                    return self.reply({"major": "1", "minor": "31", "gitVersion": "v1.31.0-fake",
                                       "gitCommit": "0" * 40, "gitTreeState": "clean",
                                       "buildDate": "2026-11-01T00:00:00Z", "goVersion": "go1.25",
                                       "compiler": "gc", "platform": "linux/arm64"})
                if u.path.startswith("/api/v1/namespaces/default/pods"):
                    return self.reply({"kind": "PodList", "apiVersion": "v1", "metadata": {"resourceVersion": "1"},
                                       "items": [{"metadata": {"name": "fake-pod", "namespace": "default"}}]})
            self.reply({"service": service, "method": "GET", "path": self.path, "host": self.headers.get("Host")})

        def do_POST(self):
            h = hashlib.sha256()
            n = 0
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                while True:
                    size = int(self.rfile.readline().split(b";")[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    d = self.rfile.read(size)
                    h.update(d)
                    n += len(d)
                    self.rfile.readline()
            else:
                left = int(self.headers.get("Content-Length", 0))
                while left:
                    d = self.rfile.read(min(left, 1 << 20))
                    h.update(d)
                    n += len(d)
                    left -= len(d)
            self.reply({"service": service, "method": "POST", "path": self.path, "len": n,
                        "sha256": h.hexdigest(), "host": self.headers.get("Host")})

    return H


def serve_http(service, port, tls_ctx=None):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), make_handler(service))
    srv.daemon_threads = True
    if tls_ctx:
        srv.socket = tls_ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


async def main(cfg):
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(os.path.join(cfg["certdir"], "server.crt"), os.path.join(cfg["certdir"], "server.key"))
    for svc in ("catalog", "gate", "ghes"):
        serve_http(svc, cfg[svc])
    serve_http("target-a", cfg["targeta"], ctx)
    servers = [await serve_dns(CLUSTER_ZONE, cfg["dns1"]), await serve_dns(CORP_ZONE, cfg["dns2"])]

    async def echo(r, w):
        try:
            while True:
                d = await r.read(1 << 16)
                if not d:
                    break
                w.write(d)
                await w.drain()
            w.write_eof()
        except ConnectionError:
            pass
        w.close()

    async def eofsha(r, w):
        h = hashlib.sha256()
        n = 0
        while True:
            d = await r.read(1 << 16)
            if not d:
                break
            h.update(d)
            n += len(d)
        await asyncio.sleep(0.2)  # answer only after the peer half-closed
        w.write(f"{n} {h.hexdigest()}\n".encode())
        await w.drain()
        w.close()

    servers.append(await asyncio.start_server(echo, "127.0.0.1", cfg["echo"]))
    servers.append(await asyncio.start_server(eofsha, "127.0.0.1", cfg["eofsha"]))

    class UEcho(asyncio.DatagramProtocol):
        def connection_made(self, tr):
            self.tr = tr

        def datagram_received(self, d, a):
            self.tr.sendto(d, a)

    await asyncio.get_running_loop().create_datagram_endpoint(UEcho, local_addr=("127.0.0.1", cfg["udpecho"]))
    print("fakecluster ready", flush=True)
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main(json.load(open(sys.argv[1]))))
    except KeyboardInterrupt:
        pass
