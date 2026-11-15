"""Unmodified Python client programs, one per case. Nothing here knows about the bridge.

  python pycases.py <case> [asyncio|uvloop]   -> prints one JSON line {"ok":..., "detail"/"error":...}

Cluster-only names: http://catalog.corp.test, https://target-a-control-plane:6443 (Kubernetes-like API,
bearer token), gate (short name: needs the pod's search domains), echo.default.svc.cluster.local:7
(TCP/UDP echo), grpc.corp.test:50051, DNS: cluster DNS 10.96.0.10, a second server 10.97.0.53.
"""
import asyncio
import json
import os
import socket
import ssl
import sys
import traceback

CAT = "http://catalog.corp.test"
TA = "https://target-a-control-plane:6443"
AUTH = {"Authorization": "Bearer test-token"}
BODY = b"x" * 100_000
CASES = {}


def case(fn):
    CASES[fn.__name__] = fn
    return fn


def check_get(j):
    assert j["service"] == "catalog" and j["host"] == "catalog.corp.test", j
    return j


def check_post(j):
    assert j["len"] == len(BODY), j
    return j


# ---------------- name resolution ----------------
@case
def getaddrinfo_fqdn():
    r = socket.getaddrinfo("catalog.corp.test", 80, type=socket.SOCK_STREAM)
    assert r[0][4][0] == "10.96.0.11", r
    return r[0][4]


@case
def getaddrinfo_short_name():
    r = socket.getaddrinfo("gate", 80, type=socket.SOCK_STREAM)
    assert r[0][4][0] == "10.96.0.12", r
    return f"gate -> {r[0][4][0]} (pod search domain default.svc.cluster.local)"


@case
def gethostbyname():
    ip = socket.gethostbyname("ghes.acme.test")
    assert ip == "10.96.0.13", ip
    return ip


@case
def getaddrinfo_nxdomain():
    try:
        socket.getaddrinfo("nope.corp.test", 80)
    except socket.gaierror as e:
        return f"gaierror as expected: {e}"
    raise AssertionError("resolved a name that does not exist")


# ---------------- sync HTTP / sockets ----------------
@case
def socket_create_connection():
    s = socket.create_connection(("catalog.corp.test", 80), 10)
    s.sendall(b"GET /raw HTTP/1.0\r\nHost: catalog.corp.test\r\n\r\n")
    data = b""
    while d := s.recv(65536):
        data += d
    assert b'"service": "catalog"' in data, data
    return f"peer {s.getpeername()}"


@case
def urllib_request():
    import urllib.request
    check_get(json.load(urllib.request.urlopen(f"{CAT}/get", timeout=10)))
    check_post(json.load(urllib.request.urlopen(urllib.request.Request(f"{CAT}/post", data=BODY), timeout=10)))
    j = json.load(urllib.request.urlopen(urllib.request.Request(f"{TA}/version", headers=AUTH), timeout=10))
    assert j["gitVersion"] == "v1.31.0-fake"
    check_post(json.load(urllib.request.urlopen(urllib.request.Request(f"{TA}/post", data=BODY, headers=AUTH),
                                                timeout=10)))
    return "GET+POST http and https (verified)"


@case
def requests_lib():
    import requests
    check_get(requests.get(f"{CAT}/get", timeout=10).json())
    check_post(requests.post(f"{CAT}/post", data=BODY, timeout=10).json())
    assert requests.get(f"{TA}/version", headers=AUTH, timeout=10).json()["gitVersion"] == "v1.31.0-fake"
    check_post(requests.post(f"{TA}/post", data=BODY, headers=AUTH, timeout=10).json())
    return f"requests {requests.__version__}: GET+POST http and https"


@case
def urllib3_lib():
    import urllib3
    pm = urllib3.PoolManager()
    check_get(pm.request("GET", f"{CAT}/get").json())
    check_post(pm.request("POST", f"{CAT}/post", body=BODY).json())
    assert pm.request("GET", f"{TA}/version", headers=AUTH).json()["gitVersion"] == "v1.31.0-fake"
    check_post(pm.request("POST", f"{TA}/post", body=BODY, headers=AUTH).json())
    return f"urllib3 {urllib3.__version__}"


@case
def httpx_sync():
    import httpx
    with httpx.Client(timeout=10) as c:
        check_get(c.get(f"{CAT}/get").json())
        check_post(c.post(f"{CAT}/post", content=BODY).json())
        assert c.get(f"{TA}/version", headers=AUTH).json()["gitVersion"] == "v1.31.0-fake"
        check_post(c.post(f"{TA}/post", content=BODY, headers=AUTH).json())
    return f"httpx {httpx.__version__} sync"


@case
def kubernetes_client():
    from kubernetes import client, config
    config.load_kube_config()  # KUBECONFIG: copied unchanged from the pod
    pods = client.CoreV1Api().list_namespaced_pod("default")
    v = client.VersionApi().get_code()
    return f"context {config.list_kube_config_contexts()[1]['name']}: pods {[p.metadata.name for p in pods.items]}, {v.git_version}"


@case
def grpcio():
    import grpc
    ch = grpc.insecure_channel("grpc.corp.test:50051")
    say = ch.unary_unary("/demo.Echo/Say")
    r = say(b"bridge", timeout=10)
    assert r == b"hello bridge", r
    return f"grpcio {grpc.__version__}: {r!r}"


# ---------------- DNS libraries (sync) ----------------
@case
def dnspython_resolver():
    import dns.resolver
    a = [r.address for r in dns.resolver.resolve("catalog.corp.test", "A")]
    assert a == ["10.96.0.11"], a
    srv = [str(r) for r in dns.resolver.resolve("_http._tcp.catalog.corp.test", "SRV")]
    txt = [r.strings[0].decode() for r in dns.resolver.resolve("catalog.corp.test", "TXT")]
    aaaa = [r.address for r in dns.resolver.resolve("echo.default.svc.cluster.local", "AAAA")]
    assert srv == ["0 5 80 catalog.corp.test."] and txt == ["mockyard=catalog"] and aaaa == ["fd00:96::15"]
    big = dns.resolver.resolve("big.corp.test", "A")
    assert len(big) == 40, len(big)
    try:
        dns.resolver.resolve("nope.corp.test", "A")
        raise AssertionError("no NXDOMAIN")
    except dns.resolver.NXDOMAIN:
        pass
    ns = dns.resolver.get_default_resolver().nameservers
    return f"A/SRV/TXT/AAAA ok, big.corp.test 40 records (TC->TCP), NXDOMAIN ok; nameservers {ns}"


@case
def dnspython_short_name():
    import dns.resolver
    r = dns.resolver.get_default_resolver()
    a = [x.address for x in dns.resolver.resolve("gate", "A", search=True)]
    assert a == ["10.96.0.12"], a
    return f"gate (search=True) -> {a}, search {[str(d) for d in r.search]}, ndots {r.ndots}"


@case
def dnspython_query_explicit_server():
    import dns.message
    import dns.query
    q = dns.message.make_query("only-corp.example.test", "A")
    r = dns.query.udp(q, "10.97.0.53", timeout=5)
    a1 = r.answer[0][0].address
    q = dns.message.make_query("catalog.corp.test", "A")
    a2 = dns.query.tcp(q, "10.97.0.53", timeout=5).answer[0][0].address
    q = dns.message.make_query("catalog.corp.test", "A")
    a3 = dns.query.udp(q, "10.96.0.10", timeout=5).answer[0][0].address
    assert (a1, a2, a3) == ("10.96.0.11", "10.97.9.9", "10.96.0.11"), (a1, a2, a3)
    return "udp+tcp to 10.97.0.53 answered by that server; udp to 10.96.0.10 by the cluster DNS"


@case
def dnspython_query_laptop_resolver():
    import dns.message
    import dns.query
    out = []
    for ns in [ln.split()[1] for ln in open("/etc/resolv.conf") if ln.startswith("nameserver")]:
        q = dns.message.make_query("catalog.corp.test", "A")
        a = dns.query.udp(q, ns, timeout=5).answer[0][0].address
        q = dns.message.make_query("catalog.corp.test", "A")
        b = dns.query.tcp(q, ns, timeout=5).answer[0][0].address
        assert a == b == "10.96.0.11", (ns, a, b)
        out.append(ns)
    return f"udp+tcp queries to every laptop resolver {out} answered by the cluster DNS"


@case
def udp_socket():
    infos = socket.getaddrinfo("echo.default.svc.cluster.local", 7, socket.AF_INET, socket.SOCK_DGRAM)
    dst = infos[0][4]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    s.sendto(b"ping-sendto", dst)
    d, src = s.recvfrom(2048)
    assert d == b"ping-sendto" and src == ("10.96.0.15", 7), (d, src)
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.settimeout(5)
    c.connect(("echo.default.svc.cluster.local", 7))
    c.send(b"ping-connected")
    assert c.recv(2048) == b"ping-connected"
    return f"sendto/recvfrom (source {src}) and connect/send/recv (peer {c.getpeername()})"


# ---------------- async ----------------
def tls_ctx():
    return ssl.create_default_context()


@case
async def asyncio_open_connection():
    r, w = await asyncio.open_connection("catalog.corp.test", 80)
    w.write(b"GET /raw HTTP/1.0\r\nHost: catalog.corp.test\r\n\r\n")
    data = await r.read()
    assert b'"service": "catalog"' in data
    r, w = await asyncio.open_connection("target-a-control-plane", 6443, ssl=tls_ctx())
    w.write(b"GET /version HTTP/1.0\r\nHost: x\r\nAuthorization: Bearer test-token\r\n\r\n")
    data = await r.read()
    assert b"v1.31.0-fake" in data, data
    return "plain + TLS (hostname verified)"


@case
async def loop_getaddrinfo():
    r = await asyncio.get_running_loop().getaddrinfo("gate", 80, type=socket.SOCK_STREAM)
    assert r[0][4][0] == "10.96.0.12", r
    return r[0][4]


@case
async def httpx_async():
    import httpx
    async with httpx.AsyncClient(timeout=10) as c:
        check_get((await c.get(f"{CAT}/get")).json())
        check_post((await c.post(f"{CAT}/post", content=BODY)).json())
        assert (await c.get(f"{TA}/version", headers=AUTH)).json()["gitVersion"] == "v1.31.0-fake"
        check_post((await c.post(f"{TA}/post", content=BODY, headers=AUTH)).json())
    return "GET+POST http and https"


async def _aiohttp(connector=None):
    import aiohttp
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.get(f"{CAT}/get") as r:
            check_get(await r.json())
        async with s.post(f"{CAT}/post", data=BODY) as r:
            check_post(await r.json())
        async with s.get(f"{TA}/version", headers=AUTH) as r:
            assert (await r.json())["gitVersion"] == "v1.31.0-fake"
        async with s.post(f"{TA}/post", data=BODY, headers=AUTH) as r:
            check_post(await r.json())
        async with s.get("http://gate/x") as r:
            assert (await r.json())["service"] == "gate"
        res = type(s.connector._resolver).__name__
    return f"aiohttp {aiohttp.__version__}, resolver {res}: GET+POST http/https + short name gate"


@case
async def aiohttp_default():
    return await _aiohttp()


@case
async def aiohttp_threaded_resolver():
    import aiohttp
    return await _aiohttp(aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver()))


@case
async def aiodns_lib():
    import aiodns
    r = aiodns.DNSResolver(timeout=5)
    res = await r.query("catalog.corp.test", "A")
    txt = repr(res)
    assert "10.96.0.11" in txt, txt
    big = await r.query("big.corp.test", "A")
    gai = await r.getaddrinfo("gate", port=80)
    g = repr(gai)
    assert "10.96.0.12" in g, g
    return f"query A ok, big.corp.test {txt.count('10.96') and len(repr(big))>0}, getaddrinfo short name gate ok"


@case
async def dnspython_async():
    import dns.asyncresolver
    a = [r.address for r in await dns.asyncresolver.resolve("catalog.corp.test", "A")]
    assert a == ["10.96.0.11"], a
    big = await dns.asyncresolver.resolve("big.corp.test", "A")
    assert len(big) == 40
    return "A, TC->TCP (40 records)"


@case
async def dnspython_async_short_name():
    import dns.asyncresolver
    g = [r.address for r in await dns.asyncresolver.resolve("gate", "A", search=True)]
    assert g == ["10.96.0.12"], g
    return f"gate (search=True) -> {g}"


@case
async def dnspython_async_query_explicit():
    import dns.asyncquery
    import dns.message
    q = dns.message.make_query("only-corp.example.test", "A")
    r = await dns.asyncquery.udp(q, "10.97.0.53", timeout=5)
    a = r.answer[0][0].address
    q = dns.message.make_query("catalog.corp.test", "A")
    b = (await dns.asyncquery.tcp(q, "10.97.0.53", timeout=5)).answer[0][0].address
    assert (a, b) == ("10.96.0.11", "10.97.9.9"), (a, b)
    return "udp + tcp to explicit server 10.97.0.53"


@case
async def asyncio_datagram():
    loop = asyncio.get_running_loop()
    got = loop.create_future()

    class P(asyncio.DatagramProtocol):
        def datagram_received(self, d, a):
            if not got.done():
                got.set_result((d, a))

    tr, _ = await loop.create_datagram_endpoint(P, remote_addr=("echo.default.svc.cluster.local", 7))
    tr.sendto(b"dgram-connected")
    d, a = await asyncio.wait_for(got, 5)
    tr.close()
    assert d == b"dgram-connected", d
    got2 = loop.create_future()

    class P2(asyncio.DatagramProtocol):
        def datagram_received(self, d, a):
            if not got2.done():
                got2.set_result((d, a))

    tr2, _ = await loop.create_datagram_endpoint(P2, local_addr=("0.0.0.0", 0))
    tr2.sendto(b"dgram-unconnected", ("10.96.0.15", 7))
    d2, a2 = await asyncio.wait_for(got2, 5)
    tr2.close()
    assert d2 == b"dgram-unconnected" and a2[:2] == ("10.96.0.15", 7), (d2, a2)
    return f"connected endpoint (from {a}) and unconnected sendto (from {a2})"


def main():
    name = sys.argv[1]
    loop = sys.argv[2] if len(sys.argv) > 2 else "asyncio"
    fn = CASES[name]
    try:
        if asyncio.iscoroutinefunction(fn):
            if loop == "uvloop":
                import uvloop
                with asyncio.Runner(loop_factory=uvloop.new_event_loop) as r:
                    res = r.run(asyncio.wait_for(fn(), 25))
            else:
                res = asyncio.run(asyncio.wait_for(fn(), 25))
        else:
            res = fn()
        print(json.dumps({"ok": True, "detail": str(res)}))
    except BaseException as e:
        tb = traceback.extract_tb(e.__traceback__)
        where = f"{os.path.basename(tb[-1].filename)}:{tb[-1].lineno}" if tb else ""
        print(json.dumps({"ok": False, "error": f"{type(e).__module__}.{type(e).__name__}: {e}"[:400],
                          "where": where}))


if __name__ == "__main__":
    main()
