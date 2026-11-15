"""Runtime-neutral relay tests (raw TCP/UDP through forwarders, SOCKS5, HTTP proxy, inbound)."""
import asyncio
import hashlib
import http.client
import os
import signal
import socket
import statistics
import struct
import threading
import time

import lab

MB = 1 << 20
PATTERN = hashlib.sha256(b"mockyard").digest() * 2048


# ---------------- local "applications" (laptop side) ----------------
async def app_echo(r, w):
    try:
        while d := await r.read(1 << 16):
            w.write(d)
            await w.drain()
        w.write_eof()
    except ConnectionError:
        pass
    w.close()


async def app_eofsha(r, w):
    h, n = hashlib.sha256(), 0
    while d := await r.read(1 << 16):
        h.update(d)
        n += len(d)
    await asyncio.sleep(0.2)
    w.write(f"{n} {h.hexdigest()}\n".encode())
    await w.drain()
    w.close()


async def app_http(r, w):
    try:
        while True:
            head = await r.readuntil(b"\r\n\r\n")
            q = head.split(b" ", 2)[1]
            if q.startswith(b"/stall"):
                await asyncio.sleep(float(q.split(b"=")[1]))
            body = b'{"app": "laptop"}'
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await w.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        w.close()


async def start_apps(ports_):
    srvs = []
    for fn, p in zip((app_echo, app_eofsha, app_http), ports_):
        srvs.append(await asyncio.start_server(fn, "127.0.0.1", p, backlog=1024))
    return srvs


# ---------------- helpers ----------------
async def echo_roundtrip(host, port, payload):
    r, w = await asyncio.open_connection(host, port)

    async def send():
        for i in range(0, len(payload), 1 << 16):
            w.write(payload[i:i + (1 << 16)])
            await w.drain()
        w.write_eof()

    st = asyncio.ensure_future(send())
    got = bytearray()
    while d := await r.read(1 << 16):
        got += d
    await st
    w.close()
    return bytes(got) == payload


async def eofsha(host, port, nbytes):
    r, w = await asyncio.open_connection(host, port)
    h = hashlib.sha256()
    left = nbytes
    while left:
        chunk = PATTERN[:min(left, len(PATTERN))]
        w.write(chunk)
        h.update(chunk)
        left -= len(chunk)
        await w.drain()
    w.write_eof()  # half-close; the answer comes after
    line = (await r.readline()).decode().split()
    w.close()
    return int(line[0]) == nbytes and line[1] == h.hexdigest()


async def socks_open(agent_port, host, port):
    r, w = await asyncio.open_connection("127.0.0.1", agent_port)
    w.write(b"\x05\x01\x00")
    await r.readexactly(2)
    hb = host.encode()
    w.write(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack("!H", port))
    rep = await r.readexactly(10)
    return rep[1], r, w


def timed(fn):
    t = time.perf_counter()
    v = fn()
    return v, time.perf_counter() - t


# ---------------- tests ----------------
async def t_concurrency(env, R):
    """600 streams open at the same time (200 outbound via forwarder, 200 outbound via SOCKS5 by name,
    200 inbound); at most 64 connects in flight because macOS caps every listen queue at
    kern.ipc.somaxconn=128 and answers overflow with a reset; then all 600 exchange 64 KiB concurrently.
    Observation only (not asserted): an unpaced burst of 200 SOCKS connects and 200 inbound round trips."""
    fwd = env.api("route", ip="10.96.0.15", port=7, proto="tcp")["port"]
    svc_echo = env.inbound[0]
    sem = asyncio.Semaphore(64)

    async def opener(kind):
        try:
            return await _opener(kind)
        except Exception as e:
            return f"{kind}: {e!r}"[:120]

    async def _opener(kind):
        async with sem:
            if kind == "socks":
                code, r, w = await socks_open(env.agent_port, "echo.default.svc.cluster.local", 7)
                assert code == 0
            else:
                r, w = await asyncio.open_connection("127.0.0.1", fwd if kind == "fwd" else svc_echo)
            w.write(b"hello")  # make sure the far end is connected before counting the stream as open
            await r.readexactly(5)
            return r, w

    async def exchange(rw, p):
        r, w = rw
        w.write(p)
        w.write_eof()
        got = bytearray()
        while d := await r.read(1 << 16):
            got += d
        w.close()
        return bytes(got) == p

    t = time.perf_counter()
    kinds = ["fwd"] * 200 + ["socks"] * 200 + ["in"] * 200
    conns = await asyncio.gather(*[opener(k) for k in kinds])
    t_open = time.perf_counter() - t
    errors = [c for c in conns if isinstance(c, str)]
    if errors:
        import collections
        R["concurrency"] = {"ok": False, "open errors": dict(collections.Counter(errors))}
        return
    res = await asyncio.gather(*[exchange(c, os.urandom(65536)) for c in conns])
    dt = time.perf_counter() - t
    # observation only: unpaced bursts at one listener
    async def burst_in(p):
        try:
            return await echo_roundtrip("127.0.0.1", svc_echo, p)
        except OSError as e:
            return type(e).__name__

    async def burst_socks():
        try:
            code, r, w = await socks_open(env.agent_port, "echo.default.svc.cluster.local", 7)
            w.close()
            return code == 0
        except OSError as e:
            return type(e).__name__

    def summary(xs):
        return {"ok": sum(1 for b in xs if b is True),
                "failed": {k: sum(1 for b in xs if b == k) for k in set(xs) if k is not True}}

    burst = summary(await asyncio.gather(*[burst_in(b"b" * 1000) for _ in range(200)]))
    burst_s = summary(await asyncio.gather(*[burst_socks() for _ in range(200)]))
    R["concurrency"] = {"ok": all(res), "streams open at once": len(res), "open s": round(t_open, 2),
                        "total s": round(dt, 2),
                        "observation: unpaced burst of 200 inbound round trips": burst,
                        "observation: unpaced burst of 200 SOCKS connects": burst_s,
                        "detail": "200 outbound via forwarder + 200 outbound via SOCKS5 (domain name) + 200 inbound, "
                                  "all open simultaneously, 64 KiB echoed and compared byte-for-byte"}


async def t_bulk(env, R):
    fwd_sha = env.api("route", ip="10.96.0.15", port=9, proto="tcp")["port"]
    fwd_cat = env.api("route", ip="10.96.0.11", port=80, proto="tcp")["port"]
    n = 100 * MB
    out = {}
    for label, host, port in (("outbound upload (half-close, then answer)", "127.0.0.1", fwd_sha),
                              ("inbound upload (half-close, then answer)", "127.0.0.1", env.inbound[1]),
                              ("direct baseline upload", "127.0.0.1", env.fp["eofsha"])):
        t = time.perf_counter()
        ok = await eofsha(host, port, n)
        dt = time.perf_counter() - t
        out[label] = {"ok": ok, "MB/s": round(100 / dt, 1)}

    def download(port):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        c.request("GET", f"/bytes?n={n}", headers={"Host": "catalog.corp.test"})
        resp = c.getresponse()
        h, got = hashlib.sha256(), 0
        while d := resp.read(1 << 20):
            h.update(d)
            got += len(d)
        exp = hashlib.sha256()
        left = n
        while left:
            k = min(left, len(PATTERN))
            exp.update(PATTERN[:k])
            left -= k
        return got == n and h.hexdigest() == exp.hexdigest()

    for label, port in (("outbound download 100 MB (HTTP GET)", fwd_cat), ("direct baseline download", env.fp["catalog"])):
        ok, dt = await asyncio.to_thread(timed, lambda p=port: download(p))
        out[label] = {"ok": ok, "MB/s": round(100 / dt, 1)}
    payload = os.urandom(100 * MB)
    t = time.perf_counter()
    ok = await echo_roundtrip("127.0.0.1", env.inbound[0], payload)
    out["inbound echo 100 MB both directions at once"] = {"ok": ok, "MB/s": round(100 / (time.perf_counter() - t), 1)}
    R["bulk_100MB_and_half_close"] = {"ok": all(v["ok"] for v in out.values()), "detail": out}


async def t_refusals(env, R):
    out = {}
    # inbound: application not listening
    t = time.perf_counter()
    r, w = await asyncio.open_connection("127.0.0.1", env.inbound[3])
    w.write(b"POST /hook HTTP/1.1\r\nHost: app\r\nContent-Length: 2\r\n\r\nhi")
    try:
        d = await asyncio.wait_for(r.read(), 15)
        how = f"EOF with {len(d)} bytes"
    except ConnectionResetError:
        how = "connection reset (RST)"
    out["inbound, app not listening"] = {"caller sees": how, "after s": round(time.perf_counter() - t, 2),
                                         "ok": how.startswith("connection reset")}
    # outbound refusals
    code, r, w = await socks_open(env.agent_port, "echo.default.svc.cluster.local", 8)
    out["SOCKS5 CONNECT to closed port"] = {"reply": code, "ok": code == 5}
    code, r, w = await socks_open(env.agent_port, "nope.corp.test", 80)
    out["SOCKS5 CONNECT to unknown name"] = {"reply": code, "ok": code == 4}
    r, w = await asyncio.open_connection("127.0.0.1", env.agent_port)
    w.write(b"CONNECT echo.default.svc.cluster.local:8 HTTP/1.1\r\nHost: x\r\n\r\n")
    line = (await r.readline()).decode().strip()
    out["HTTP CONNECT to closed port"] = {"status": line, "ok": "502" in line}
    w.close()
    fwd = env.api("route", ip="10.96.0.15", port=8, proto="tcp")["port"]
    s = socket.create_connection(("127.0.0.1", fwd), 5)
    try:
        d = s.recv(10)
        how = f"connect() succeeded, then EOF ({d!r})"
    except ConnectionResetError:
        how = "connect() succeeded, then ECONNRESET on first read"
    s.close()
    out["preloaded app (forwarder) to closed port"] = {"app sees": how, "ok": "ECONNRESET" in how}
    R["refusals"] = {"ok": all(v["ok"] for v in out.values()), "detail": out}


async def t_reconnect(env, R):
    out = {}
    svc = env.inbound[0]
    fwd = env.api("route", ip="10.96.0.15", port=7, proto="tcp")["port"]
    # an outbound stream that is open while the agent dies
    r0, w0 = await asyncio.open_connection("127.0.0.1", fwd)
    w0.write(b"x")
    await r0.readexactly(1)
    lab.stop(env.agent, signal.SIGKILL)
    try:
        d = await asyncio.wait_for(r0.read(), 5)
        out["open outbound stream when agent killed"] = f"closed (EOF, {len(d)} bytes)"
    except ConnectionResetError:
        out["open outbound stream when agent killed"] = "reset"
    # inbound call arriving while no agent: held by the server, served after the agent returns
    t = time.perf_counter()
    held = asyncio.ensure_future(echo_roundtrip("127.0.0.1", svc, b"held-call" * 1000))
    await asyncio.sleep(2)
    await asyncio.to_thread(env.start_agent)
    ok = await asyncio.wait_for(held, 20)
    out["inbound call during 2 s agent outage"] = {"ok": ok, "completed after s": round(time.perf_counter() - t, 2)}
    # a call when the agent stays away longer than the server's grace
    lab.stop(env.agent, signal.SIGKILL)
    t = time.perf_counter()
    try:
        ok2 = await echo_roundtrip("127.0.0.1", svc, b"late")
        how = f"echo ok={ok2}"
    except ConnectionResetError:
        how = "reset"
    out[f"inbound call, agent away > grace ({env.grace}s)"] = {"caller sees": how,
                                                              "after s": round(time.perf_counter() - t, 2)}
    await asyncio.to_thread(env.start_agent)
    # server restart: the agent reconnects by itself
    lab.stop(env.server, signal.SIGKILL)
    await asyncio.sleep(1)
    await asyncio.to_thread(env.start_server)
    t = time.perf_counter()
    await asyncio.to_thread(env.wait_connected, 20)
    ok3 = await echo_roundtrip("127.0.0.1", svc, b"after-server-restart")
    out["server restart"] = {"agent reconnected after s": round(time.perf_counter() - t, 2), "inbound ok": ok3,
                             "reconnects": env.api("stats")["stats"]["reconnects"]}
    fwd2 = env.api("route", ip="10.96.0.15", port=7, proto="tcp")["port"]
    out["forwarder port after agent restart"] = {"before": fwd, "after": fwd2,
                                                 "note": "new agent process allocates new ports; see findings"}
    R["agent_and_server_restart"] = {"ok": ok and ok3 and how == "reset", "detail": out}


async def t_latency(env, R):
    N = 300

    def run(port, keepalive, host_hdr="catalog.corp.test", proxy=False):
        lat = []
        c = None
        for _ in range(N):
            if c is None or not keepalive:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            t = time.perf_counter()
            path = "http://catalog.corp.test/lat" if proxy else "/lat"
            c.request("GET", path, headers={"Host": host_hdr})
            c.getresponse().read()
            lat.append((time.perf_counter() - t) * 1000)
            if not keepalive:
                c.close()
        return {"median_ms": round(statistics.median(lat), 3),
                "p95_ms": round(sorted(lat)[int(N * 0.95)], 3)}

    fwd = env.api("route", ip="10.96.0.11", port=80, proto="tcp")["port"]
    out = {}
    for label, args in (("direct, new connection per request", (env.fp["catalog"], False)),
                        ("bridge forwarder, new connection per request", (fwd, False)),
                        ("direct, keep-alive", (env.fp["catalog"], True)),
                        ("bridge forwarder, keep-alive", (fwd, True)),
                        ("HTTP proxy absolute-URI (one request per connection)", (env.agent_port, False, "x", True)),
                        ("inbound: direct to laptop app, keep-alive", (env.app_ports[2], True)),
                        ("inbound: via server+agent, keep-alive", (env.inbound[2], True)),
                        ("inbound: via server+agent, new connection", (env.inbound[2], False))):
        out[label] = await asyncio.to_thread(run, *args)
    R["latency_http_get"] = {"ok": True, "requests_each": N, "detail": out}


async def t_udp(env, R):
    out = {}
    fwd = env.api("route", ip="10.96.0.15", port=7, proto="udp")["port"]

    def rtt(port, n=1000):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        lat, lost = [], 0
        for i in range(n):
            t = time.perf_counter()
            s.sendto(b"%d" % i, ("127.0.0.1", port))
            try:
                while s.recv(100) != b"%d" % i:
                    pass
                lat.append((time.perf_counter() - t) * 1000)
            except socket.timeout:
                lost += 1
        s.close()
        return {"median_ms": round(statistics.median(lat), 3), "p95_ms": round(sorted(lat)[int(len(lat) * .95)], 3),
                "lost": lost}

    out["rtt direct"] = await asyncio.to_thread(rtt, env.fp["udpecho"])
    out["rtt via bridge"] = await asyncio.to_thread(rtt, fwd)

    def many():
        socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(50)]
        for s in socks:
            s.settimeout(3)
        for rnd in range(20):
            for i, s in enumerate(socks):
                s.sendto(f"{i}:{rnd}".encode(), ("127.0.0.1", fwd))
        bad = 0
        for i, s in enumerate(socks):
            for rnd in range(20):
                d = s.recv(100).decode()
                if not d.startswith(f"{i}:"):
                    bad += 1
            s.close()
        return bad

    bad = await asyncio.to_thread(many)
    out["50 sockets x 20 datagrams, replies to the right socket"] = {"misrouted": bad, "ok": bad == 0}

    def big():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        s.settimeout(3)
        p = os.urandom(9000)
        s.sendto(p, ("127.0.0.1", fwd))
        ok = s.recv(65535) == p
        s.close()
        return ok

    out["9000-byte datagram"] = {"ok": await asyncio.to_thread(big)}
    before = env.api("stats")["udp_assocs"]
    await asyncio.sleep(env.udp_idle + 2.5)
    after = env.api("stats")["udp_assocs"]
    again = await asyncio.to_thread(rtt, fwd, 5)
    out[f"idle timeout {env.udp_idle}s"] = {"associations before": before, "after idle": after,
                                            "traffic after expiry": again["lost"] == 0,
                                            "ok": after == 0 and again["lost"] == 0}

    # SOCKS5 UDP ASSOCIATE (for non-preloaded clients), destination by name
    def socks_udp():
        t = socket.create_connection(("127.0.0.1", env.agent_port), 5)
        t.sendall(b"\x05\x01\x00")
        t.recv(2)
        t.sendall(b"\x05\x03\x00\x01\0\0\0\0\0\0")
        rep = t.recv(10)
        bport = struct.unpack("!H", rep[8:10])[0]
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.settimeout(3)
        name = b"echo.default.svc.cluster.local"
        u.sendto(b"\0\0\0\x03" + bytes([len(name)]) + name + struct.pack("!H", 7) + b"via-socks-udp",
                 ("127.0.0.1", bport))
        d = u.recv(2048)
        u.close()
        t.close()
        return d.endswith(b"via-socks-udp")

    out["SOCKS5 UDP ASSOCIATE by name"] = {"ok": await asyncio.to_thread(socks_udp)}
    R["udp"] = {"ok": all(v.get("ok", True) for v in out.values() if isinstance(v, dict)), "detail": out}


def stall_test(R, seconds):
    """Own server+agent pair (the reconnect test kills the main agent). 120 s pause both ways."""
    async def go():
        app_ports = lab.ports(3)
        env = lab.Env("stall", inbound=[app_ports[0] + 10000], maps=[f"{app_ports[0] + 10000}={app_ports[2]}"],
                      fake=FAKE[0])
        env.app_ports = app_ports
        srvs = await start_apps(app_ports)
        fwd = env.api("route", ip="10.96.0.11", port=80, proto="tcp")["port"]

        def call(port, path, host):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=seconds + 60)
            t = time.perf_counter()
            c.request("GET", path, headers={"Host": host})
            body = c.getresponse().read()
            return len(body) > 0, round(time.perf_counter() - t, 1)

        a, b = await asyncio.gather(asyncio.to_thread(call, fwd, f"/stall?s={seconds}", "catalog.corp.test"),
                                    asyncio.to_thread(call, env.inbound[0], f"/stall={seconds}", "app"))
        for s in srvs:
            s.close()
        lab.stop(env.agent)
        lab.stop(env.server)
        return a, b

    try:
        a, b = asyncio.run(go())
        R["stall_120s"] = {"ok": a[0] and b[0] and a[1] >= seconds and b[1] >= seconds,
                           "detail": {"outbound request with a server pause": {"ok": a[0], "seconds": a[1]},
                                      "inbound request with a handler pause": {"ok": b[0], "seconds": b[1]}}}
    except Exception as e:
        R["stall_120s"] = {"ok": False, "error": repr(e)}


FAKE = [None]


def run_all(stall_seconds=120, during=None):
    R = {}
    app_ports = lab.ports(4)  # echo, eofsha, http, dead (nothing listens)
    svc = [p + 10000 for p in app_ports]
    for p in svc:
        assert lab.port_free(p), p
    env = lab.Env("relay", inbound=svc, maps=[f"{s}={a}" for s, a in zip(svc, app_ports)], udp_idle=3, grace=6)
    env.app_ports = app_ports
    FAKE[0] = env
    th = threading.Thread(target=stall_test, args=(R, stall_seconds))
    th.start()

    async def main():
        srvs = await start_apps(app_ports[:3])
        for t in (t_concurrency, t_bulk, t_refusals, t_latency, t_udp, t_reconnect):
            t0 = time.perf_counter()
            try:
                await t(env, R)
            except Exception as e:
                import traceback
                R[t.__name__] = {"ok": False, "error": repr(e), "tb": traceback.format_exc()[-800:]}
            print(f"  relay test {t.__name__} done in {time.perf_counter() - t0:.1f}s", flush=True)
        for s in srvs:
            s.close()

    asyncio.run(main())
    if during:
        during(env)
    th.join()
    return R, env
