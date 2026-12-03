"""TLS PoC: on-demand leaves, a uvicorn HTTPS listener, the proxy port, and real clients configured
by environment variables only. Exits 0 when everything matches the recorded expectations.

usage: uv run python pocs/tls/run.py   (from the repository root; output under pocs/tls/out/)

Client caches (a venv with requests+httpx, node_modules with axios) live in out/cache/ and are
created when missing (needs the network once); everything else in out/run/ is recreated.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import tlspoc  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs12  # noqa: E402

OUT = HERE / "out" / "run"
CACHE = HERE / "out" / "cache"
VENV_PY = CACHE / "venv" / "bin" / "python"
NODE_MODULES = CACHE / "node" / "node_modules"
VENDOR = "api.vendor.test"
PUBLIC = "www.example.com"  # resolves publicly; must never be contacted
FAILURES: list[str] = []
LISTENER_GAPS: list[str] = []
LOG: list[str] = []


def say(msg: str) -> None:
    print(msg, flush=True)
    LOG.append(msg)


def check(cond: bool, what: str) -> None:
    say(f"  [{'ok' if cond else 'FAIL'}] {what}")
    if not cond:
        FAILURES.append(what)


# ------------------------------------------------------------------------------- server


class Server:
    def __init__(self) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        self.events = OUT / "events.jsonl"
        self._seen = 0

    def start(self) -> dict[str, Any]:
        self.proc = subprocess.Popen([sys.executable, str(HERE / "server.py"), str(OUT)],
                                     stdout=open(OUT / "server.log", "wb"),
                                     stderr=subprocess.STDOUT)
        for _ in range(300):
            if (OUT / "ready.json").exists():
                return json.loads((OUT / "ready.json").read_text())
            if self.proc.poll() is not None:
                raise SystemExit(f"server died: {(OUT / 'server.log').read_text()}")
            time.sleep(0.02)
        raise SystemExit("server did not start")

    def all_events(self) -> list[dict[str, Any]]:
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text().splitlines() if line]

    def new_events(self) -> list[dict[str, Any]]:
        time.sleep(0.05)  # let the server write
        evs = self.all_events()
        out, self._seen = evs[self._seen:], len(evs)
        return out

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


# ------------------------------------------------------------------------- raw helpers


def connect_tunnel(proxy: int, target: str) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", proxy), timeout=10)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += s.recv(4096)
    assert reply.startswith(b"HTTP/1.1 200"), reply
    return s


def http_exchange(sock: Any, req: bytes) -> tuple[int, dict[str, str], bytes]:
    sock.sendall(req)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("closed before response head")
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:])}
    n = int(headers.get("content-length", "0"))
    while len(body) < n:
        body += sock.recv(65536)
    return status, headers, body


def get(path: str, host: str, extra: str = "") -> bytes:
    return f"GET {path} HTTP/1.1\r\nHost: {host}\r\n{extra}\r\n".encode()


# ---------------------------------------------------------------------------- sections


def proxy_mechanics(srv: Server, ports: dict[str, int], ca: Path) -> None:
    say("\n== proxy port mechanics (in-process raw sockets) ==")
    P = ports["proxy"]
    client_ctx = ssl.create_default_context(cafile=str(ca))
    client_ctx.set_alpn_protocols(["h2", "http/1.1"])
    srv.new_events()

    # keep-alive: three requests in one tunnel
    raw = connect_tunnel(P, f"{VENDOR}:443")
    tls = client_ctx.wrap_socket(raw, server_hostname=VENDOR)
    bodies = [json.loads(http_exchange(tls, get(f"/k{i}", VENDOR))[2]) for i in range(3)]
    tls.close()
    check(all(b["scheme"] == "https" and b["host"] == VENDOR for b in bodies),
          "CONNECT + TLS: scope scheme https, Host api.vendor.test")
    check(all(b["proxy"]["connect"] == f"{VENDOR}:443" for b in bodies),
          "the CONNECT target is in the scope (mockyard.proxy.connect)")
    check(bodies[0]["tls"]["sni"] == VENDOR and bodies[0]["tls"]["version"] == "TLSv1.3"
          and bodies[0]["tls"]["alpn"] == "http/1.1", "SNI, TLS version and ALPN in the scope")
    reqs = [e for e in srv.new_events() if e["event"] == "request"]
    check(len(reqs) == 3 and len({tuple(e["client"]) for e in reqs}) == 1,
          "keep-alive: 3 requests over one tunnel (one client port)")

    # a 4 MiB upload through a tunnel (flow control over the TLS transport)
    raw = connect_tunnel(P, f"{VENDOR}:443")
    tls = client_ctx.wrap_socket(raw, server_hostname=VENDOR)
    big = b"x" * (4 << 20)
    st, _, body = http_exchange(tls, f"POST /upload HTTP/1.1\r\nHost: {VENDOR}\r\n"
                                     f"Content-Length: {len(big)}\r\n\r\n".encode() + big)
    tls.close()
    check(st == 200 and json.loads(body)["body_len"] == len(big),
          "4 MiB POST through a tunnel arrives whole")
    early = [e for e in srv.all_events() if e["event"] == "early_data_replayed"]
    say(f"    requests that arrived before start_tls returned (buffered, replayed): {len(early)}")

    # plain HTTP in absolute form, keep-alive on the proxy connection
    s = socket.create_connection(("127.0.0.1", P), timeout=10)
    b1 = json.loads(http_exchange(s, get(f"http://{VENDOR}/abs?q=1", "wrong.example"))[2])
    b2 = json.loads(http_exchange(s, get(f"http://{PUBLIC}/two", PUBLIC))[2])
    st, _, _ = http_exchange(s, f"CONNECT {VENDOR}:443 HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    s.close()
    check(b1["scheme"] == "http" and b1["host"] == VENDOR and b1["path"] == "/abs"
          and b1["query"] == "q=1",
          "absolute-form GET http://host/path: origin-form path, URL host wins over Host")
    check(b2["host"] == PUBLIC, "second absolute-form request on the same proxy connection")
    check(st == 405, "CONNECT after a plain request on the same connection: 405 (by design)")

    # absolute-form https:// over a plain connection (what axios does with a proxy)
    s = socket.create_connection(("127.0.0.1", P), timeout=10)
    b = json.loads(http_exchange(s, get(f"https://{VENDOR}/axios-style", VENDOR))[2])
    s.close()
    check(b["scheme"] == "https" and b["host"] == VENDOR,
          "absolute-form GET https://host/ over plain HTTP is answered as https")

    # CONNECT to port 80: plain HTTP in the tunnel
    raw = connect_tunnel(P, f"{VENDOR}:80")
    b = json.loads(http_exchange(raw, get("/tunnel80", VENDOR))[2])
    raw.close()
    check(b["scheme"] == "http" and b["proxy"]["connect"] == f"{VENDOR}:80",
          "CONNECT host:80 then plain HTTP in the tunnel")

    # an IP target and no SNI: the leaf for the CONNECT target is served
    raw = connect_tunnel(P, "10.1.2.3:443")
    nosni = ssl.create_default_context(cafile=str(ca))
    tls = nosni.wrap_socket(raw, server_hostname="10.1.2.3")  # Python sends no SNI for an IP
    b = json.loads(http_exchange(tls, get("/ip", "10.1.2.3"))[2])
    tls.close()
    check(b["tls"]["sni"] is None and b["host"] == "10.1.2.3",
          "CONNECT 10.1.2.3:443 without SNI: leaf for the target (IP SAN verified by client)")

    # a client that drops mid-handshake
    srv.new_events()
    raw = connect_tunnel(P, "drop.vendor.test:443")
    raw.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")  # truncated ClientHello
    raw.close()
    time.sleep(0.2)
    evs = srv.new_events()
    failed = [e for e in evs if e["event"] == "handshake_failed"]
    say(f"    events: {[{k: e.get(k) for k in ('listener', 'sni', 'target', 'reason')} for e in failed]}")  # noqa: E501
    check(any(e["target"] == "drop.vendor.test:443" for e in failed),
          "mid-handshake drop: observed server-side with the target")
    raw = connect_tunnel(P, f"{VENDOR}:443")
    tls = client_ctx.wrap_socket(raw, server_hostname=VENDOR)
    ok = http_exchange(tls, get("/after-drop", VENDOR))[0] == 200
    tls.close()
    check(ok, "the proxy still serves after the drop")

    # a client that rejects the certificate
    srv.new_events()
    raw = connect_tunnel(P, f"reject.{VENDOR}:443")
    try:
        ssl.create_default_context().wrap_socket(raw, server_hostname=f"reject.{VENDOR}")
        rejected = False
    except ssl.SSLCertVerificationError as exc:
        rejected = True
        say(f"    client side: {exc.verify_message}")
    raw.close()
    time.sleep(0.2)
    evs = [e for e in srv.new_events() if e["event"] == "handshake_failed"]
    say(f"    events: {[{k: e.get(k) for k in ('listener', 'sni', 'target', 'reason')} for e in evs]}")  # noqa: E501
    check(rejected and len(evs) == 1 and evs[0]["sni"] == f"reject.{VENDOR}"
          and evs[0]["target"] == f"reject.{VENDOR}:443" and "does not trust" in evs[0]["reason"],
          "untrusting client: one handshake_failed with SNI, target and reason, server-side")


def listener_checks(srv: Server, ports: dict[str, int], ca: Path) -> None:
    say("\n== HTTPS listeners: TLS by the protocol (start_tls) vs by uvicorn (config.ssl) ==")
    ctx = ssl.create_default_context(cafile=str(ca))
    for name in ("https", "https_uvicorn"):
        H = ports[name]
        with socket.create_connection(("127.0.0.1", H)) as raw, \
                ctx.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            b = json.loads(http_exchange(tls, get("/nosni", f"127.0.0.1:{H}"))[2])
            cert = tls.getpeercert()
        check(b["scheme"] == "https" and b["tls"]["sni"] is None,
              f"{name}: no SNI (IP literal): default leaf, scope scheme https")
        check(("IP Address", "127.0.0.1") in cert["subjectAltName"]
              and ("DNS", "localhost") in cert["subjectAltName"], f"{name}: default leaf names "
              "localhost, 127.0.0.1, ::1")
        with socket.create_connection(("127.0.0.1", H)) as raw, \
                ctx.wrap_socket(raw, server_hostname=VENDOR) as tls:
            b = json.loads(http_exchange(tls, get("/sni", VENDOR))[2])
        check(b["tls"]["sni"] == VENDOR and b["tls"]["version"] == "TLSv1.3",
              f"{name}: SNI name and TLS version in the scope")
        # plain HTTP to the HTTPS port
        srv.new_events()
        with socket.create_connection(("127.0.0.1", H)) as s:
            s.sendall(get("/", "x"))
            try:
                s.recv(100)
            except OSError:
                pass
        evs = [e for e in srv.new_events() if e["event"] == "handshake_failed"]
        check(bool(evs) and "plain HTTP" in evs[0]["reason"], f"{name}: plain HTTP to the "
              f"HTTPS port is reported: {evs[0]['reason'] if evs else None}")
        # untrusting clients: Python (sends an alert) and Node (closes without an alert)
        for who, argv in (("python", [sys.executable, "-c", "import ssl,socket,sys;"
                                      "s=socket.create_connection(('127.0.0.1',int(sys.argv[1])))"
                                      ";ssl.create_default_context().wrap_socket(s,"
                                      "server_hostname='localhost')", str(H)]),
                          ("node", [node_bin() or "node", str(HERE / "clients/node_client.mjs"),
                                    "https", f"https://localhost:{H}/"])):
            if who == "node" and not node_bin():
                continue
            subprocess.run(argv, capture_output=True, env={"PATH": "/usr/bin:/bin"})
            time.sleep(0.2)
            evs = [e for e in srv.new_events() if e["event"] == "handshake_failed"]
            say(f"    {name} / untrusting {who}: {[e['reason'] for e in evs]}")
            if name == "https":
                check(len(evs) == 1 and evs[0]["sni"] == "localhost",
                      f"{name}: untrusting {who} client reported with its SNI")
            else:
                LISTENER_GAPS.append(f"{who}: {'reported' if evs else 'NOT reported'}")


def bench(ports: dict[str, int], ca: Path, n: int = 200) -> dict[str, Any]:
    say("\n== timings ==")
    ctx = ssl.create_default_context(cafile=str(ca))

    def hs(port: int, name: str, proxy: bool = False) -> float:
        t0 = time.perf_counter()
        raw = (connect_tunnel(port, f"{name}:443") if proxy
               else socket.create_connection(("127.0.0.1", port)))
        tls = ctx.wrap_socket(raw, server_hostname=name)
        dt = time.perf_counter() - t0
        tls.close()
        return dt * 1000

    def stats(xs: list[float]) -> dict[str, float]:
        xs = sorted(xs)
        return {"n": len(xs), "median_ms": round(statistics.median(xs), 3),
                "p95_ms": round(xs[int(len(xs) * 0.95) - 1], 3)}

    H, P = ports["https"], ports["proxy"]
    hs(H, "bench.test")
    out = {"listener_cached": stats([hs(H, "bench.test") for _ in range(n)]),
           "listener_first_mint": stats([hs(H, f"n{i}.first.test") for i in range(50)]),
           "proxy_cached": stats([hs(P, "bench.test", True) for _ in range(n)]),
           "proxy_first_mint": stats([hs(P, f"p{i}.first.test", True) for i in range(50)])}
    for k, v in out.items():
        say(f"  {k}: {v}")
    return out


# ------------------------------------------------------------------------------ clients


def node_bin() -> str | None:
    return shutil.which("node")


def java_bin() -> str | None:
    j = shutil.which("java")
    if not j:
        return None
    r = subprocess.run([j, "-version"], capture_output=True, text=True)
    return j if r.returncode == 0 else None


def client_cmds() -> dict[str, Any]:
    git = subprocess.run(["xcrun", "-f", "git"], capture_output=True, text=True).stdout.strip() \
        if sys.platform == "darwin" else shutil.which("git")
    cmds: dict[str, Any] = {
        "curl": lambda u: ["/usr/bin/curl", "-sS", "--max-time", "10", u] if
        Path("/usr/bin/curl").exists() else [shutil.which("curl"), "-sS", u],
        "git": lambda u: [git or "git", "ls-remote", u.rstrip("/") + "/repo.git"],
    }
    for lib in ("urllib", "requests", "httpx"):
        cmds[f"python {lib}"] = (lambda lib: lambda u: [str(VENV_PY), "-I",
                                                         str(HERE / "clients/py_client.py"),
                                                         lib, u])(lib)
    node = node_bin()
    for lib in ("fetch", "https", "axios"):
        cmds[f"node {lib}"] = None if not node else (
            lambda lib: lambda u: [node, str(HERE / "clients/node_client.mjs"), lib, u,
                                   str(NODE_MODULES)])(lib)
    java = java_bin()
    cmds["java HttpClient"] = None if not java else (
        lambda u: [java, str(HERE / "clients/JavaClient.java"), u])
    go = shutil.which("go")
    cmds["go net/http"] = None if not go else "present but not wired"
    return cmds


def run_client(argv: list[str], env: dict[str, str]) -> tuple[bool, str]:
    base = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(OUT / "home"),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "LANG": "C"}
    if sys.platform == "darwin":  # the xcrun git shim and java need these to find themselves
        for k in ("DEVELOPER_DIR", "TMPDIR"):
            if os.environ.get(k):
                base[k] = os.environ[k]
    try:
        r = subprocess.run(argv, env={**base, **env}, capture_output=True, text=True,
                           timeout=60)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    out = r.stdout + r.stderr
    ok = r.returncode == 0 and ("mockyard-tls-poc" in out or "refs/heads/main" in out)
    err = [ln for ln in r.stderr.splitlines() if ln.strip() and "Picked up" not in ln]
    causes = [ln for ln in err if ln.startswith(("Caused by", "Exception in"))]
    if causes:  # Java: the innermost "Caused by" says why
        err = causes
    return ok, ("" if ok else (err[-1] if err else out.strip()[-200:])[:220])


def matrix(srv: Server, ports: dict[str, int], files: dict[str, Path]) -> list[dict[str, Any]]:
    say("\n== client matrix (subprocess, environment variables only) ==")
    P = ports["proxy"]
    url = f"http://127.0.0.1:{P}"
    proxy = {"HTTPS_PROXY": url, "https_proxy": url, "HTTP_PROXY": url, "http_proxy": url,
             "NO_PROXY": "127.0.0.1,localhost,::1", "no_proxy": "127.0.0.1,localhost,::1"}
    ca, bundle = str(files["ca"]), str(files["bundle"])
    node_proxy = {"NODE_USE_ENV_PROXY": "1"}
    java_opts = (f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={P} -Dhttp.proxyHost=127.0.0.1"
                 f" -Dhttp.proxyPort={P} -Djavax.net.ssl.trustStore={files['p12']}"
                 " -Djavax.net.ssl.trustStorePassword=changeit"
                 " -Djavax.net.ssl.trustStoreType=PKCS12")
    java_proxy_only = (f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={P} "
                       f"-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort={P}")
    # (client, variant label, env, url kind, expected ok)
    rows: list[tuple[str, str, dict[str, str], str, bool]] = [
        ("curl", "proxy vars, no CA", proxy, "vendor", False),
        ("curl", "CURL_CA_BUNDLE=ca.pem", {**proxy, "CURL_CA_BUNDLE": ca}, "vendor", True),
        ("curl", "SSL_CERT_FILE=ca-bundle.pem", {**proxy, "SSL_CERT_FILE": bundle}, "vendor",
         True),
        ("curl", "CURL_CA_BUNDLE, public name", {**proxy, "CURL_CA_BUNDLE": ca}, "public",
         True),
        ("curl", "http_proxy (lowercase)", {"http_proxy": url}, "http", True),
        ("curl", "HTTP_PROXY only (uppercase)", {"HTTP_PROXY": url}, "http", False),
        ("git", "proxy vars, no CA", proxy, "vendor", False),
        ("git", "GIT_SSL_CAINFO=ca.pem", {**proxy, "GIT_SSL_CAINFO": ca}, "vendor", True),
        ("git", "SSL_CERT_FILE=ca-bundle.pem", {**proxy, "SSL_CERT_FILE": bundle}, "vendor",
         False),
        ("git", "CURL_CA_BUNDLE=ca-bundle.pem", {**proxy, "CURL_CA_BUNDLE": bundle}, "vendor",
         False),
        ("git", "GIT_SSL_CAINFO, public name", {**proxy, "GIT_SSL_CAINFO": ca}, "public",
         True),
        ("git", "http_proxy", proxy, "http", True),
    ]
    for lib in ("urllib", "requests", "httpx"):
        c = f"python {lib}"
        rows += [(c, "proxy vars, no CA", proxy, "vendor", False),
                 (c, "SSL_CERT_FILE=ca-bundle.pem", {**proxy, "SSL_CERT_FILE": bundle},
                  "vendor", lib != "requests"),
                 (c, "REQUESTS_CA_BUNDLE=ca-bundle.pem",
                  {**proxy, "REQUESTS_CA_BUNDLE": bundle}, "vendor", lib == "requests"),
                 (c, "SSL_CERT_FILE + REQUESTS_CA_BUNDLE, public name",
                  {**proxy, "SSL_CERT_FILE": bundle, "REQUESTS_CA_BUNDLE": bundle}, "public",
                  True),
                 (c, "HTTP_PROXY", proxy, "http", True)]
    for lib in ("fetch", "https", "axios"):
        c = f"node {lib}"
        extra = {"NODE_EXTRA_CA_CERTS": ca}
        rows += [(c, "proxy vars only (no NODE_USE_ENV_PROXY), CA",
                  {**proxy, **extra}, "vendor", lib == "axios"),
                 (c, "NODE_USE_ENV_PROXY=1, no CA", {**proxy, **node_proxy}, "vendor",
                  False),
                 (c, "NODE_USE_ENV_PROXY=1 + NODE_EXTRA_CA_CERTS",
                  {**proxy, **node_proxy, **extra}, "vendor", True),
                 (c, "same, public name", {**proxy, **node_proxy, **extra}, "public", True),
                 (c, "NODE_USE_ENV_PROXY=1, plain http", {**proxy, **node_proxy}, "http",
                  True)]
    rows += [("java HttpClient", "HTTPS_PROXY etc. only, no JAVA_TOOL_OPTIONS", proxy,
              "vendor", False),
             ("java HttpClient", "JAVA_TOOL_OPTIONS proxy props, no trust store",
              {"JAVA_TOOL_OPTIONS": java_proxy_only}, "vendor", False),
             ("java HttpClient", "JAVA_TOOL_OPTIONS proxy + truststore.p12",
              {"JAVA_TOOL_OPTIONS": java_opts}, "vendor", True),
             ("java HttpClient", "same, public name", {"JAVA_TOOL_OPTIONS": java_opts},
              "public", True),
             ("java HttpClient", "same, plain http", {"JAVA_TOOL_OPTIONS": java_opts}, "http",
              True),
             ("go net/http", "-", proxy, "vendor", True)]
    urls = {"vendor": f"https://{VENDOR}/", "public": f"https://{PUBLIC}/",
            "http": f"http://{VENDOR}/"}
    cmds = client_cmds()
    results = []
    srv.new_events()
    for client, label, env, kind, expect in rows:
        cmd = cmds.get(client)
        if cmd is None or isinstance(cmd, str):
            res = {"client": client, "variant": label, "url": urls[kind], "ok": None,
                   "detail": "not present on this machine", "expected": None, "server": []}
            results.append(res)
            say(f"  [n/a ] {client:16} {label}: not present on this machine")
            continue
        ok, detail = run_client(cmd(urls[kind]), env)
        evs = srv.new_events()
        server = [
            {k: e.get(k) for k in ("event", "target", "sni", "reason", "scheme", "host",
                                   "proxy", "listener") if e.get(k) is not None}
            for e in evs if e["event"] in ("connect", "request", "handshake_failed")]
        via_proxy = any(e["event"] == "request" and e.get("proxy") for e in evs)
        match = ok == expect
        tag = ("ok  " if ok else "fail") + ("" if match else " !! UNEXPECTED")
        say(f"  [{tag}] {client:16} {label} -> {urls[kind]}"
            + ("" if ok else f"\n           client: {detail}")
            + "".join(f"\n           server: {s}" for s in server
                      if s["event"] == "handshake_failed"))
        if not match:
            FAILURES.append(f"matrix: {client} / {label}: ok={ok}, expected {expect}")
        if ok and not via_proxy:
            FAILURES.append(f"matrix: {client} / {label}: succeeded but not via the proxy")
        results.append({"client": client, "variant": label, "url": urls[kind], "ok": ok,
                        "expected": expect, "detail": detail, "via_proxy": via_proxy,
                        "env": sorted(env), "server": server})
    return results


# -------------------------------------------------------------------------------- trust


class _Hello(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"marker": "mockyard-tls-poc", "server": "corp"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: Any) -> None:
        pass


def additive_trust(srv: Server, ports: dict[str, int], files: dict[str, Path]) -> dict[str, Any]:
    say("\n== additive trust ==")
    # a stand-in corporate CA and a server it signed (127.0.0.1, reached directly via NO_PROXY)
    corp_dir = OUT / "corp"
    corp, corp_key, _ = tlspoc.load_or_create_ca(corp_dir)
    from cryptography.hazmat.primitives.asymmetric import ec

    k = ec.generate_private_key(ec.SECP256R1())
    leaf = tlspoc.mint_leaf(corp, corp_key, k, ["localhost", "127.0.0.1"])
    (corp_dir / "leaf.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    (corp_dir / "leaf-key.pem").write_bytes(k.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(corp_dir / "leaf.pem", corp_dir / "leaf-key.pem")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Hello)
    httpd.socket = sctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    corp_url = f"https://127.0.0.1:{httpd.server_address[1]}/"
    env_ca = tlspoc.pem_certs(files["ca"].read_bytes())
    P = ports["proxy"]
    proxy = {"HTTPS_PROXY": f"http://127.0.0.1:{P}", "NO_PROXY": "127.0.0.1,localhost"}
    out: dict[str, Any] = {}
    try:
        # 1. caller already has SSL_CERT_FILE (the corporate bundle): bundle = it + env CA
        base, src = tlspoc.base_trust({"SSL_CERT_FILE": str(corp_dir / "ca.pem")})
        b1 = OUT / "trust" / "ca-bundle-corp.pem"
        b1.parent.mkdir(exist_ok=True)
        n = tlspoc.write_bundle(b1, base, env_ca)
        check(src == "$SSL_CERT_FILE" and n == 2, f"bundle from {src}: {n} certificates")
        for name, u, extra in (("corp server direct", corp_url, {}),
                               ("vendor via proxy", f"https://{VENDOR}/", proxy)):
            ok, d = run_client([str(VENV_PY), "-I", str(HERE / "clients/py_client.py"),
                                "urllib", u], {"SSL_CERT_FILE": str(b1), **extra})
            check(ok, f"python urllib with SSL_CERT_FILE=bundle reaches {name} {d}")
        # 2. nothing set: default roots + env CA; a public host still verifies
        base, src = tlspoc.base_trust({})
        b2 = OUT / "trust" / "ca-bundle-default.pem"
        n = tlspoc.write_bundle(b2, base, env_ca)
        out["default_base"] = f"{base} ({src}), {n} certificates with the env CA"
        say(f"  default base on this machine: {out['default_base']}")
        r = subprocess.run([str(VENV_PY), "-I", str(HERE / "clients/py_client.py"), "urllib",
                            "https://pypi.org/simple/"],
                           env={"PATH": "/usr/bin:/bin", "SSL_CERT_FILE": str(b2)},
                           capture_output=True, text=True, timeout=60)
        err = (r.stderr.strip().splitlines() or [""])[-1]
        if r.returncode != 0 and "CERTIFICATE_VERIFY_FAILED" not in err:
            out["public_direct"] = f"skipped (no network?): {err}"
            say(f"  [skip] public host direct: {err}")
        else:
            out["public_direct"] = r.returncode == 0
            check(r.returncode == 0, "default-roots bundle still verifies a public host "
                  "(pypi.org, direct)")
        # 3. stable when run again with SSL_CERT_FILE pointing at the bundle itself
        before = b2.read_bytes()
        base, _ = tlspoc.base_trust({"SSL_CERT_FILE": str(b2)})
        tlspoc.write_bundle(b2, base, env_ca)
        check(b2.read_bytes() == before, "rebuilding from its own output is stable")
        # 4. NODE_EXTRA_CA_CERTS already set: merged file = existing extra + env CA
        node = node_bin()
        if node:
            merged = OUT / "trust" / "node-extra.pem"
            tlspoc.write_bundle(merged, corp_dir / "ca.pem", env_ca)
            for name, u, extra in (("corp server direct", corp_url, {}),
                                   ("vendor via proxy", f"https://{VENDOR}/",
                                    {**proxy, "NODE_USE_ENV_PROXY": "1"})):
                ok, d = run_client([node, str(HERE / "clients/node_client.mjs"), "fetch", u],
                                   {"NODE_EXTRA_CA_CERTS": str(merged), **extra})
                check(ok, f"node fetch with merged NODE_EXTRA_CA_CERTS reaches {name} {d}")
        # 5. what the corporate source looks like on this machine (fetch/doctor.py's logic)
        out["os_private_cas"] = os_private_cas()
        say(f"  OS trust store CAs that are not public roots (doctor's export set): "
            f"{out['os_private_cas']}")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return out


def os_private_cas() -> Any:
    try:
        sys.path.insert(0, str(HERE.parents[1] / "src"))
        from mockyard.core import trust as fd
    except Exception as exc:  # noqa: BLE001
        return f"not checked: {exc}"
    t0 = time.perf_counter()
    public = {fd.pem_der(p) for p in fd.public_pems()}
    n_all, private = 0, []
    for pem in fd.os_trust_store_pems():
        n_all += 1
        try:
            c = x509.load_pem_x509_certificate(pem.encode())
            bc = c.extensions.get_extension_for_class(x509.BasicConstraints).value
        except Exception:  # noqa: BLE001
            continue
        if bc.ca and c.public_bytes(serialization.Encoding.DER) not in public:
            private.append(c.subject.rfc4514_string()[:60])
    return {"os_store_certs": n_all, "private_cas": private,
            "ms": round((time.perf_counter() - t0) * 1000)}


# ----------------------------------------------------------------------------- shutdown


def graceful_shutdown(srv: Server, ports: dict[str, int], ca: Path) -> None:
    say("\n== graceful shutdown ==")
    result: dict[str, Any] = {}

    def slow() -> None:
        try:
            raw = connect_tunnel(ports["proxy"], f"{VENDOR}:443")
            tls = ssl.create_default_context(cafile=str(ca)).wrap_socket(
                raw, server_hostname=VENDOR)
            st, h, b = http_exchange(tls, get("/slow?s=1.5", VENDOR))
            result.update(status=st, connection=h.get("connection"))
        except Exception as exc:  # noqa: BLE001
            result["error"] = repr(exc)

    # an idle tunnel and an idle half-open CONNECT must not hold the shutdown
    idle = connect_tunnel(ports["proxy"], f"{VENDOR}:443")
    idle_tls = ssl.create_default_context(cafile=str(ca)).wrap_socket(idle,
                                                                       server_hostname=VENDOR)
    half = socket.create_connection(("127.0.0.1", ports["proxy"]))
    half.sendall(b"CONNECT half.test:443 HTTP/1.1\r\n")
    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.4)
    t0 = time.perf_counter()
    assert srv.proc is not None
    srv.proc.send_signal(signal.SIGTERM)
    t.join(10)
    srv.proc.wait(10)
    took = time.perf_counter() - t0
    idle_tls.close()
    half.close()
    check(result.get("status") == 200, f"in-flight request through the tunnel completed "
          f"({result})")
    check(took < 3.0, f"server exited {took:.2f}s after SIGTERM (idle tunnel + half CONNECT "
          "open)")
    closed = True
    for p in ports.values():
        try:
            socket.create_connection(("127.0.0.1", p), timeout=1).close()
            closed = False
        except OSError:
            pass
    check(closed, "no listener left behind")


# --------------------------------------------------------------------------------- main


def ensure_caches() -> None:
    if not VENV_PY.exists():
        subprocess.run(["uv", "venv", "-q", "--python", "3.13", str(CACHE / "venv")], check=True)
        subprocess.run(["uv", "pip", "install", "-q", "--python", str(VENV_PY), "requests",
                        "httpx"], check=True)
    if node_bin() and not (NODE_MODULES / "axios").exists():
        (CACHE / "node").mkdir(parents=True, exist_ok=True)
        (CACHE / "node" / "package.json").write_text('{"name":"poc","private":true}')
        subprocess.run(["npm", "install", "--silent", "axios"], cwd=CACHE / "node", check=True)


def versions() -> dict[str, str]:
    def v(cmd: list[str]) -> str:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            return (r.stdout + r.stderr).strip().splitlines()[0]
        except Exception:  # noqa: BLE001
            return "not present on this machine"

    import cryptography
    import uvicorn

    py = subprocess.run([str(VENV_PY), "-c", "import sys,ssl,requests,httpx,urllib3;print("
                         "sys.version.split()[0], ssl.OPENSSL_VERSION, 'requests', "
                         "requests.__version__, 'httpx', httpx.__version__, 'urllib3', "
                         "urllib3.__version__)"], capture_output=True, text=True).stdout.strip()
    axios = ""
    if (NODE_MODULES / "axios" / "package.json").exists():
        axios = json.loads((NODE_MODULES / "axios" / "package.json").read_text())["version"]
    return {"server python": f"{sys.version.split()[0]} {ssl.OPENSSL_VERSION}",
            "cryptography": cryptography.__version__, "uvicorn": uvicorn.__version__,
            "curl": v(["/usr/bin/curl", "-V"]), "git": v(["git", "--version"]),
            "client python": py, "node": v(["node", "--version"]), "axios": axios,
            "java": v(["java", "-version"]), "go": v(["go", "version"]),
            "os": v(["sw_vers", "-productVersion"]) if sys.platform == "darwin" else v(
                ["uname", "-sr"])}


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "home").mkdir(parents=True)
    ensure_caches()
    srv = Server()
    report: dict[str, Any] = {"versions": versions()}
    try:
        ports = srv.start()["ports"]
        say(f"server: {ports}")
        ca = OUT / "ca" / "ca.pem"
        env_ca = tlspoc.pem_certs(ca.read_bytes())
        base, src = tlspoc.base_trust({k: v for k, v in os.environ.items()})
        files = {"ca": ca, "bundle": OUT / "ca" / "ca-bundle.pem",
                 "p12": OUT / "ca" / "truststore.p12"}
        tlspoc.write_bundle(files["bundle"], base, env_ca)
        files["p12"].write_bytes(pkcs12.serialize_java_truststore(
            [pkcs12.PKCS12Certificate(env_ca[0], b"mockyard")],
            serialization.BestAvailableEncryption(b"changeit")))
        ev = srv.all_events()
        report["ca_ms"] = next(e for e in ev if e["event"] == "ca")["ms"]
        listener_checks(srv, ports, ca)
        proxy_mechanics(srv, ports, ca)
        say(f"  uvicorn config.ssl listener, untrusting clients: {LISTENER_GAPS}")
        report["uvicorn_ssl_gaps"] = LISTENER_GAPS
        report["timings"] = bench(ports, ca)
        report["matrix"] = matrix(srv, ports, files)
        report["trust"] = additive_trust(srv, ports, files)
        mints = [e for e in srv.all_events() if e["event"] == "mint"]
        report["mint_ms"] = {"n": len(mints),
                             "median_ms": statistics.median(e["ms"] for e in mints),
                             "max_ms": max(e["ms"] for e in mints),
                             "median_sign_ms": statistics.median(e["sign_ms"] for e in mints)}
        say(f"\nCA creation: {report['ca_ms']} ms; leaf mint (sign + SSLContext + load): "
            f"{report['mint_ms']}")
        graceful_shutdown(srv, ports, ca)
    finally:
        srv.stop()
        report["failures"] = FAILURES
        (OUT / "report.json").write_text(json.dumps(report, indent=2))
    say(f"\nversions: {json.dumps(report['versions'], indent=1)}")
    say(f"\n{'FAILED: ' + '; '.join(FAILURES) if FAILURES else 'all checks passed'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
