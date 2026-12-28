"""What a bridged process starts (git, curl, kubectl) and the agent's proxy they go through:
routing, the shell's own proxy, ``--block-unknown-hosts``."""

from __future__ import annotations

import base64
import http.server
import json
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mockyard.devbridge import upstream
from mockyard.devbridge.run import read_env_file

from .conftest import LAPTOP, PY, shell_env, wait_for
from .test_preload import FAKE_LAPTOP
from .test_relay import socks_connect_code

pytestmark = pytest.mark.timeout(60)


class Web(http.server.BaseHTTPRequestHandler):
    """A web server on the laptop, or (absolute URIs and CONNECT) a proxy that wants a
    password. Answers with its own name."""

    protocol_version = "HTTP/1.0"

    def do_GET(self) -> None:
        self.server.seen.append((self.command, self.path, self.headers["Proxy-Authorization"]))
        if self.server.password and self.headers["Proxy-Authorization"] != self.server.password:
            self.send_error(407)
            return
        self.send_response(200)
        self.end_headers()
        if self.command == "CONNECT":
            while self.rfile.readline().strip():  # the request inside the tunnel
                pass
            self.wfile.write(b"HTTP/1.0 200 OK\r\nVia: corp\r\n\r\n")
        self.wfile.write(self.server.label.encode())

    do_CONNECT = do_GET

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def web() -> Iterator[Any]:
    servers = []

    def start(label: str, password: str = "") -> Any:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
        srv.label, srv.seen, srv.port = label, [], srv.server_address[1]
        srv.password = password and "Basic " + base64.b64encode(password.encode()).decode()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def fetch(proxy: int, url: str, *, tunnel: bool = False) -> tuple[int, str]:
    """(status, body) of ``url`` through the agent's proxy; the CONNECT's own when it fails."""
    hostport, _, path = url.removeprefix("http://").partition("/")
    if ":" not in hostport:
        hostport += ":80"
    with socket.create_connection(("127.0.0.1", proxy), 10) as s:
        s.settimeout(15)
        f = s.makefile("rb")
        if tunnel:
            s.sendall(f"CONNECT {hostport} HTTP/1.1\r\nHost: {hostport}\r\n\r\n".encode())
            status = f.readline()
            if b" 200 " not in status:
                return int(status.split()[1]), f.read().decode().partition("\r\n\r\n")[2]
            while f.readline() != b"\r\n":
                pass
        target = f"/{path}" if tunnel else url
        s.sendall(f"GET {target} HTTP/1.0\r\nHost: {hostport}\r\n\r\n".encode())
        status = f.readline()
        return int(status.split()[1]), f.read().decode().partition("\r\n\r\n")[2]


def start(make_lab: Any, *extra: str, env: dict[str, str] | None = None) -> Any:
    lab = make_lab()
    lab.start_server()
    lab.start_agent(list(extra), env=env)
    return lab


# ------------------------------------------------------------------------- real programs


def in_app(lab: Any, argv: list[str], **env: str) -> str:
    """Run ``argv`` as a child of a bridged Python process; its stdout."""
    if shutil.which(argv[0]) is None:
        pytest.skip(f"no {argv[0]} on PATH")
    return lab.run_py(f"""
        import subprocess, sys
        p = subprocess.run({argv!r}, capture_output=True, text=True, timeout=20)
        print(p.stdout)
        sys.exit(p.returncode and f"exit {{p.returncode}}: {{p.stderr}}")
    """, env=lab.env(**env)).stdout


@pytest.mark.parametrize("url", ["http://catalog.corp.test/repo.git",
                                 "https://secure.corp.test/repo.git"])
def test_git_reaches_a_cluster_name(lab, url) -> None:
    out = in_app(lab, ["git", "-c", "credential.helper=", "ls-remote", url],
                 GIT_SSL_CAINFO=str(lab.cluster.certdir / "ca.crt"), GIT_TERMINAL_PROMPT="0",
                 GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    assert "ab" * 20 + "\trefs/heads/main" in out


def test_curl_reaches_cluster_names_and_addresses(lab) -> None:
    ca = str(lab.cluster.certdir / "ca.crt")
    out = in_app(lab, ["curl", "-qsSf", "--cacert", ca, "http://gate/one",
                       "https://secure.corp.test/two", "http://10.96.0.11/three"])
    assert all(p in out for p in ('"/one"', '"/two"', '"/three"')), out


def test_kubectl_reaches_an_in_cluster_api_server(lab, tmp_path) -> None:
    ca = base64.b64encode((lab.cluster.certdir / "ca.crt").read_bytes()).decode()
    cfg = tmp_path / "kubeconfig"
    cfg.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "a",
        "clusters": [{"name": "a", "cluster": {"server": "https://target-a-control-plane:6443",
                                               "certificate-authority-data": ca}}],
        "contexts": [{"name": "a", "context": {"cluster": "a", "user": "a"}}],
        "users": [{"name": "a", "user": {"token": "test-token"}}]}))
    out = in_app(lab, ["kubectl", "--kubeconfig", str(cfg), "get", "--raw", "/version"])
    assert "v1.31.0-fake" in out


# ------------------------------------------------------------------------- the process itself


def test_python_does_not_use_the_agents_proxy(lab) -> None:
    """A refused connection stays an exception (through the proxy it would be a 502 response),
    while children inherit the variables."""
    out = lab.run_py("""
        import os, sys
        assert "urllib.request" not in sys.modules  # nothing imported at startup
        import subprocess, urllib.error, urllib.request, httpx
        assert os.environ["HTTP_PROXY"] == os.environ["MOCKYARD_DEV_PROXY"]
        for scheme in ("http", "https"):
            assert scheme not in urllib.request.getproxies(), urllib.request.getproxies()
            assert scheme not in urllib.request.getproxies_environment()
        try:
            print("urllib", urllib.request.urlopen("http://closed.corp.test/", timeout=10))
        except urllib.error.HTTPError as e:
            print("urllib answered", e.code)
        except OSError as e:
            print("urllib raised")
        try:
            print("httpx answered", httpx.get("http://closed.corp.test/", timeout=10))
        except httpx.TransportError as e:
            print("httpx raised")
        print("child", subprocess.check_output(["sh", "-c", "echo $http_proxy"], text=True))
        os.environ["HTTP_PROXY"] = "http://set.by.the.app:1"
        assert urllib.request.getproxies()["http"] == "http://set.by.the.app:1"
    """).stdout
    assert "urllib raised" in out and "httpx raised" in out and "answered" not in out, out
    assert f"child http://127.0.0.1:{lab.proxy_port()}" in out


def test_urllib_imported_before_the_preload(lab, tmp_path) -> None:
    lab.run_py("""
        import importlib.util, os, sys, urllib.request
        assert "http" in urllib.request.getproxies()
        spec = importlib.util.spec_from_file_location("late", os.environ["PRELOAD"])
        late = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(late)
        assert late.activate({**os.environ, "MOCKYARD_DEV_CONTROL": os.environ["CONTROL"]})
        assert "http" not in urllib.request.getproxies(), urllib.request.getproxies()
    """, env={**{k: v for k, v in lab.env().items() if k != "MOCKYARD_DEV_CONTROL"},
              "CONTROL": str(lab.control),
              "PRELOAD": str(Path(upstream.__file__).with_name("preload.py"))})


# ------------------------------------------------------------------------- the laptop's side


def test_proxy_dials_from_the_laptop_what_is_not_the_clusters(make_lab, web) -> None:
    site = web("laptop")
    lab = start(make_lab, "--direct", "catalog.corp.test,10.96.0.11/32")
    proxy = lab.proxy_port()
    for host in ("laptop-only.example", "192.0.2.80", "localhost", "127.0.0.1",
                 "catalog.corp.test", "10.96.0.11"):  # the last two by --direct
        url = f"http://{host}:{site.port}/x"
        assert fetch(proxy, url) == (200, "laptop"), host
        assert fetch(proxy, url, tunnel=True) == (200, "laptop"), host
        assert socks_connect_code(proxy, host, site.port) == 0, host
    status, body = fetch(proxy, "http://nowhere.example/", tunnel=True)
    assert status == 502 and "neither in the cluster nor on this machine" in body
    assert socks_connect_code(proxy, "nowhere.example", 80) == 4
    assert fetch(proxy, "http://gate/c")[0] == 200  # the cluster's as before
    # nothing but the names the server was asked for went to its side
    assert {e["data"]["dest"] for e in lab.server_events("stream")
            if e["data"]["result"] == "ok"} <= {"gate:80"}


def test_socks_udp_from_the_laptop(make_lab) -> None:
    lab = start(make_lab)
    echo = lab.cluster.ports["udpecho"]
    with socket.create_connection(("127.0.0.1", lab.proxy_port()), 10) as c, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        c.sendall(b"\x05\x01\x00")
        assert c.recv(2) == b"\x05\x00"
        c.sendall(b"\x05\x03\x00\x01" + b"\0" * 6)
        relay = int.from_bytes(c.recv(10)[8:], "big")
        host = b"laptop-only.example"
        head = b"\0\0\0\x03" + bytes([len(host)]) + host + echo.to_bytes(2, "big")
        u.settimeout(10)
        u.sendto(head + b"ping", ("127.0.0.1", relay))
        assert u.recv(1000) == head + b"ping"


# ------------------------------------------------------------------------- the shell's proxy


def test_laptop_side_goes_through_the_shells_proxy(make_lab, web) -> None:
    corp, site = web("corp", password="me:p@ss"), web("laptop")
    url = f"http://me:p%40ss@proxy.corp.example:{corp.port}"
    lab = start(make_lab, env={"HTTPS_PROXY": url, "http_proxy": url,
                               "NO_PROXY": ".svc,192.0.2.0/24,10.0.0.0/8"})
    proxy = lab.proxy_port()
    other = f"http://not-resolved-here.example:{site.port}/p?q=1"  # the proxy resolves it
    assert fetch(proxy, other) == (200, "corp")
    assert fetch(proxy, other, tunnel=True) == (200, "corp")
    assert [s[:2] for s in corp.seen] == [
        ("GET", other), ("CONNECT", f"not-resolved-here.example:{site.port}")]
    assert fetch(proxy, f"http://192.0.2.80:{site.port}/")[1] == "laptop"  # its NO_PROXY
    assert fetch(proxy, f"http://localhost:{site.port}/")[1] == "laptop"  # never loopback
    assert fetch(proxy, "http://gate/c")[0] == 200  # never the cluster's names
    assert fetch(proxy, "http://10.96.0.12/c")[0] == 200  # nor its addresses, NO_PROXY or not
    assert len(corp.seen) == 2
    # Python has to use the agent's proxy here: only that one chains
    out = lab.run_py(f"""
        import urllib.request
        print(urllib.request.urlopen("{other}", timeout=10).read().decode())
    """)
    assert out.stdout.strip() == "corp" and len(corp.seen) == 3
    written = lab.agent.text() + "".join(p.read_text() for p in lab.session.glob("*.json"))
    assert f"proxy.corp.example:{corp.port}" in written
    assert "p@ss" not in written and "p%40ss" not in written
    assert corp.password.split()[1] not in written


def test_a_refusing_upstream_is_named(make_lab, web) -> None:
    corp = web("corp", password="me:right")
    lab = start(make_lab, env={"https_proxy": f"http://me:wrong@127.0.0.1:{corp.port}"})
    status, body = fetch(lab.proxy_port(), "http://elsewhere.example/", tunnel=True)
    assert status == 502 and f"127.0.0.1:{corp.port} answered" in body and "407" in body
    assert "wrong" not in body


def test_upstream_variables() -> None:
    ups = upstream.from_env({"HTTP_PROXY": "corp:3128", "https_proxy": "socks5://u:secret@s:1",
                             "no_proxy": "a.example, *.b.example .c.example:8080 10.0.0.0/8 [::1]"})
    assert (ups.http.host, ups.http.port, ups.https) == ("corp", 3128, None)
    assert "HTTPS_PROXY is not an http:// proxy" in ups.note and "secret" not in ups.note
    direct = [("a.example", 80), ("x.a.example", 80), ("x.b.example", 80), ("c.example", 8080),
              ("10.1.2.3", 80), ("::1", 80)]
    assert [h for h, p in direct if ups.pick(h, p, plain=True)] == []
    for host, port in (("aa.example", 80), ("c.example", 80), ("11.0.0.1", 80)):
        assert ups.pick(host, port, plain=True) is ups.http
    assert not upstream.from_env({"HTTP_PROXY": "http://corp", "NO_PROXY": "*"}).pick(
        "x", 80, plain=True)
    # another bridge's proxy (a nested run, a sourced env file) and the agent's own port
    nested = {"HTTP_PROXY": "http://127.0.0.1:7", "grpc_proxy": "http://127.0.0.1:7"}
    assert not upstream.from_env({**nested, "MOCKYARD_DEV_CONTROL": "/x.sock"})
    own = upstream.from_env(nested)
    own.drop_own(8)
    assert own
    own.drop_own(7)
    assert not own
    assert "secret" not in repr(upstream.from_env({"HTTP_PROXY": "http://u:secret@h:1"}))


# ------------------------------------------------------------------------- run's options


def run_cmd(lab: Any, *extra: str, env: dict[str, str] | None = None, module: bool = False
            ) -> subprocess.CompletedProcess[str]:
    argv = [PY, *(["-m"] if module else [LAPTOP]), "mockyard.devbridge.run", *lab.agent_argv(),
            "--connect-timeout", "10", *extra]
    return subprocess.run(argv, env={**shell_env(), **(env or {})}, capture_output=True,
                          text=True, timeout=40)


def test_no_proxy_env(make_lab) -> None:
    lab = make_lab()
    lab.start_server()
    p = run_cmd(lab, "--no-proxy-env", "--", "env")
    assert p.returncode == 0 and "grpc_proxy=" in p.stdout, p.stderr
    assert "HTTP_PROXY" not in p.stdout.upper() and "MOCKYARD_DEV_PROXY" not in p.stdout
    assert "programs the process starts" not in p.stderr


def test_run_from_a_shell_that_sourced_its_env_file(make_lab, tmp_path) -> None:
    """The variables name this session's own agent: not an upstream, and the preload in the
    agent's own process must not ask that agent (it would wait for itself)."""
    lab = make_lab()
    lab.start_server()
    env_file = tmp_path / "dev.env"
    assert run_cmd(lab, "--env-file", str(env_file), "--", "true").returncode == 0
    t = time.monotonic()
    p = run_cmd(lab, "--", "curl", "-qsS", "http://gate/again", env=read_env_file(env_file),
                module=True)
    assert p.returncode == 0 and '"/again"' in p.stdout, p.stderr
    assert "goes through this shell's proxy" not in p.stderr
    assert time.monotonic() - t < 15


def test_detached_agent_gets_options_and_upstream(make_lab, web, tmp_path) -> None:
    corp = web("corp", password="me:hush")
    lab = make_lab()
    lab.start_server()
    env_file = tmp_path / "d.env"
    shell = {"HTTP_PROXY": f"http://me:hush@127.0.0.1:{corp.port}", "HTTPS_PROXY": "https://x:1"}
    p = run_cmd(lab, "--detach", "--proxy-env", "--direct", "laptop-only.example",
                "--env-file", str(env_file), env=shell)
    try:
        assert p.returncode == 0, p.stderr
        assert "HTTPS_PROXY is not an http:// proxy" in p.stderr
        env = read_env_file(env_file)
        proxy = int(env["HTTP_PROXY"].rpartition(":")[2])
        assert "MOCKYARD_DEV_PROXY" not in env  # Python uses the agent's proxy, which chains
        assert fetch(proxy, "http://elsewhere.example/")[1] == "corp"
        ps = subprocess.run(["ps", "-ww", "-o", "args=", "-p",
                             (lab.session / "agent.lock").read_text().strip()],
                            capture_output=True, text=True).stdout
        assert "devbridge.agent" in ps and "--direct laptop-only.example" in ps
        assert "hush" not in ps + p.stderr + env_file.read_text() + (
            lab.session / "agent.log").read_text()
    finally:
        assert run_cmd(lab, "--stop").returncode == 0


# ------------------------------------------------------------------------- blocking


def test_block_refuses_what_the_proxy_would_dial_from_the_laptop(make_lab, web) -> None:
    site = web("laptop")
    lab = start(make_lab, "--block-unknown-hosts", "--direct", "catalog.corp.test")
    proxy = lab.proxy_port()
    for host in ("laptop-only.example", "192.0.2.80"):
        for tunnel in (False, True):
            status, body = fetch(proxy, f"http://{host}:{site.port}/", tunnel=tunnel)
            assert status == 403 and body.count("\n") == 1
            assert f"blocked by --block-unknown-hosts; allow it with --direct {host}" in body
        assert socks_connect_code(proxy, host, site.port) == 2
        assert lab.agent.text().count(f"{host} is not in the cluster") == 1
    assert site.seen == []
    for host in ("localhost", "127.0.0.1", "catalog.corp.test"):
        assert fetch(proxy, f"http://{host}:{site.port}/") == (200, "laptop")
    for host in ("gate", "10.96.0.12"):
        assert fetch(proxy, f"http://{host}/c")[0] == 200


def test_block_leaves_public_names_the_cluster_resolves_to_the_cluster(make_lab) -> None:
    lab = make_lab()
    hosts = lab.workdir / "hosts"
    hosts.write_text(hosts.read_text() + "203.0.113.5 public.example\n")
    lab.server_args += ["--map-address", f"203.0.113.5:80=127.0.0.1:{lab.cluster.ports['http']}"]
    lab.start_server()
    lab.start_agent(["--block-unknown-hosts"])
    assert fetch(lab.proxy_port(), "http://public.example/p")[0] == 200
    lab.run_py("""
        import urllib.request
        assert urllib.request.urlopen("http://public.example/q", timeout=10).status == 200
    """, env=lab.env(MOCKYARD_DEV_BLOCK="1"))


BLOCKED_APP = """
    import errno, json, socket
    r = {}
    def attempt(key, call):
        try:
            r[key] = call()
        except OSError as e:
            r[key] = [type(e).__name__, str(e)]
    def tcp(host, port=80):
        with socket.create_connection((host, port), 5) as s:
            s.sendall(b"GET / HTTP/1.0\\r\\n\\r\\n")
            return s.recv(12).decode()
    # an unknown name still resolves (on the laptop); connecting to it is what is refused
    r["resolved"] = socket.gethostbyname("laptop-only.example")
    attempt("unknown", lambda: tcp("laptop-only.example"))
    attempt("ip", lambda: tcp("203.0.113.9"))
    attempt("connect_ex", lambda: socket.socket().connect_ex(("203.0.113.9", 80)))
    attempt("sendto", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(
        b"x", ("203.0.113.9", 9)))
    REACHED = []
    real = _bridge.orig_m["connect"]
    def connect(self, address):  # direct destinations: seen here instead of on the network
        if address[0].startswith(("192.0.2.", "10.96.0.12")):
            REACHED.append(address[0])
            raise TimeoutError("reached")
        return real(self, address)
    _bridge.orig_m["connect"] = connect
    attempt("direct_name", lambda: tcp("direct.example"))
    attempt("direct_ip", lambda: tcp("10.96.0.12"))
    attempt("own_name", lambda: tcp(socket.gethostname()))
    r["reached"] = REACHED
    attempt("cluster", lambda: tcp("gate"))
    print(json.dumps(r))
"""
LAPTOP_NET = FAKE_LAPTOP.replace(
    '    raise socket.gaierror(', '''    if host in ("direct.example", socket.gethostname()):
        ip = "192.0.2.10" if host == "direct.example" else "192.0.2.11"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
    raise socket.gaierror(''') + """
_bridge.orig["gethostbyname"] = lambda host: _fake_laptop(host, 0)[0][4][0]
"""


def blocked_app(lab: Any, **env: str) -> tuple[dict[str, Any], str]:
    p = lab.run_py(prelude=LAPTOP_NET, code=BLOCKED_APP, env=lab.env(
        MOCKYARD_DEV_DIRECT="direct.example,10.96.0.12/32", **env))
    return json.loads(p.stdout.splitlines()[-1]), p.stderr


def test_block_in_the_python_process(make_lab) -> None:
    lab = start(make_lab, "--block-unknown-hosts")
    r, err = blocked_app(lab, MOCKYARD_DEV_BLOCK="1")
    assert r["resolved"] == "192.0.2.77"
    for key, host in (("unknown", "laptop-only.example"), ("ip", "203.0.113.9"),
                      ("sendto", "203.0.113.9")):
        assert r[key][0] == "ConnectionRefusedError", r
        assert f"{host} is not in the cluster" in r[key][1] and f"--direct {host}" in r[key][1]
        assert err.count(f"{host} is not in the cluster") == 1  # one line per destination
    assert r["connect_ex"] == socket.errno.ECONNREFUSED
    assert r["reached"] == ["192.0.2.10", "10.96.0.12", "192.0.2.11"]
    assert r["cluster"] == "HTTP/1.1 200"


def test_block_without_the_agent_refuses(lab) -> None:
    r, err = blocked_app(lab, MOCKYARD_DEV_BLOCK="1",
                         MOCKYARD_DEV_CONTROL=str(lab.session / "missing.sock"))
    for key in ("unknown", "ip", "sendto"):
        assert r[key][0] == "ConnectionRefusedError" and "agent not reachable" in r[key][1], r
    assert r["reached"] == ["192.0.2.10", "10.96.0.12", "192.0.2.11"]
    assert "connections are refused (--block-unknown-hosts) until it is back" in err


def test_nothing_is_blocked_by_default(lab) -> None:
    lab.run_py(prelude=FAKE_LAPTOP, code="""
        import socket
        seen = []
        _bridge.orig_m["connect"] = lambda self, address: seen.append(address[0])
        socket.create_connection(("laptop-only.example", 80), 5).close()
        socket.create_connection(("203.0.113.9", 80), 5).close()
        assert seen == ["192.0.2.77", "203.0.113.9"], seen
    """)


def test_run_block_unknown_hosts(make_lab) -> None:
    lab = make_lab()
    lab.start_server()
    code = ("import os, socket; print(os.environ['MOCKYARD_DEV_BLOCK'], "
            "socket.socket().connect_ex(('203.0.113.9', 80)))")
    for args, env in ((["--block-unknown-hosts"], {}), ([], {"MOCKYARD_DEV_BLOCK": "1"})):
        p = run_cmd(lab, *args, "--", PY, "-c", code, env=env)
        assert p.stdout.split() == ["1", str(socket.errno.ECONNREFUSED)], p.stderr
        assert "are refused (--block-unknown-hosts); allow one with --direct" in p.stderr
    wait_for(lambda: not (lab.session / "agent.sock").exists(), 5, "the agent to stop")
