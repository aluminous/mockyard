"""The proxy port of `serve all` and `mockyard serve exec` (serve/tls.py ``ProxyProtocol``,
serve/localenv.py; docs/tls.md): real clients reach mocks and emulators by real hostnames with
environment variables only, and nothing is forwarded out."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from .conftest import Proc
from .test_tls import journal_events, serve_all, workspace

pytestmark = pytest.mark.timeout(180)

CLEAN = {k: v for k, v in os.environ.items()
         if k.lower() not in ("https_proxy", "http_proxy", "all_proxy", "no_proxy")
         and k not in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                       "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS", "JAVA_TOOL_OPTIONS")}
VENDOR = "api.vendor.test"


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Proc, dict[str, Path]]]:
    root = tmp_path_factory.mktemp("proxy")
    ws, _ = workspace(root)
    proc = serve_all(ws, root)
    try:
        yield proc, ws
    finally:
        proc.terminate()


def proxy_port(proc: Proc) -> int:
    return int(proc.endpoints["proxy"].rsplit(":", 1)[1])


def tunnel(port: int, target: str) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += s.recv(4096)
    assert reply.startswith(b"HTTP/1.1 200"), reply
    return s


def exchange(sock: Any, request: str) -> tuple[int, dict[str, str], bytes]:
    sock.sendall(request.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        assert chunk, "closed before the answer"
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {k.lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
    if "content-length" not in headers:  # chunked: the caller asked for Connection: close
        while chunk := sock.recv(65536):
            body += chunk
    length = int(headers.get("content-length", "0"))
    while len(body) < length:
        body += sock.recv(65536)
    return int(lines[0].split()[1]), headers, body


def get(path: str, host: str) -> str:
    return f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n"


def mock_calls(proc: Proc, mock: str) -> list[dict[str, Any]]:
    return list(httpx.get(proc.endpoints["components"]["mocks"] + "/__mocks/calls",
                          params={"mock": mock}).json()["calls"])


def test_tunnels_absolute_form_and_nothing_forwarded(served: tuple[Proc, dict[str, Path]]
                                                     ) -> None:
    proc, ws = served
    port, ca = proxy_port(proc), proc.endpoints["ca"]
    assert proc.endpoints["proxy"] == f"http://127.0.0.1:{port}"
    httpx.post(proc.endpoints["control"] + "/__admin/reset").raise_for_status()
    ctx = ssl.create_default_context(cafile=ca)

    # keep-alive: three requests over one tunnel
    with ctx.wrap_socket(tunnel(port, f"{VENDOR}:443"), server_hostname=VENDOR) as tls:
        answers = [exchange(tls, get(f"/v1/ping?n={i}", VENDOR)) for i in range(3)]
    assert [a[0] for a in answers] == [200, 200, 200]
    calls = mock_calls(proc, "vendor")
    assert [(c["scheme"], c["request"]["query"], c.get("via_proxy")) for c in calls] == [
        ("https", f"n={i}", True) for i in range(3)]
    assert calls[0]["tls"]["sni"] == VENDOR

    # absolute form keeps the query string; the URL's host wins over the Host header
    with socket.create_connection(("127.0.0.1", port)) as plain:
        status, _, _ = exchange(plain, get(f"http://{VENDOR}/v1/ping?a=1&b=2", "elsewhere"))
        assert status == 200
        # `https://` in absolute form over a plain connection is answered as https
        status, _, _ = exchange(plain, get(f"https://{VENDOR}/v1/ping", VENDOR))
        assert status == 200
    # CONNECT to port 80: plain HTTP inside the tunnel
    with tunnel(port, f"{VENDOR}:80") as raw:
        assert exchange(raw, get("/v1/ping", VENDOR))[0] == 200
    calls = mock_calls(proc, "vendor")[3:]
    assert [(c["scheme"], c["request"]["query"]) for c in calls] == [
        ("http", "a=1&b=2"), ("https", ""), ("http", "")]
    assert all(c["request"]["host"] == VENDOR and c["via_proxy"] for c in calls)

    # a publicly resolvable name is answered here (the unclaimed 501), never forwarded
    with ctx.wrap_socket(tunnel(port, "www.example.com:443"),
                         server_hostname="www.example.com") as tls:
        status, _, body = exchange(tls, "GET / HTTP/1.1\r\nHost: www.example.com\r\n"
                                        "Connection: close\r\n\r\n")
    assert status == 501 and "no mock claims host 'www.example.com'" in body.decode()
    assert mock_calls(proc, "_unclaimed")[-1]["via_proxy"] is True

    # GHES by its enterprise hostname, through the proxy
    with ctx.wrap_socket(tunnel(port, "ghes.acme.test:443"),
                         server_hostname="ghes.acme.test") as tls:
        status, _, body = exchange(tls, get("/api/v3/repos/acme/app", "ghes.acme.test"))
    assert status == 200
    assert json.loads(body)["clone_url"] == "https://ghes.acme.test/acme/app.git"

    # ... and by its subdomain-isolation names (verified TLS for each name): REST without
    # the prefix on api.<hostname>, raw files on raw.<hostname>, a 501 from the emulator (not
    # the mocks' unclaimed answer) on the ones it does not serve
    with ctx.wrap_socket(tunnel(port, "api.ghes.acme.test:443"),
                         server_hostname="api.ghes.acme.test") as tls:
        status, _, body = exchange(tls, get("/repos/acme/app", "api.ghes.acme.test"))
    assert status == 200
    assert json.loads(body)["url"] == "https://api.ghes.acme.test/repos/acme/app"
    with ctx.wrap_socket(tunnel(port, "raw.ghes.acme.test:443"),
                         server_hostname="raw.ghes.acme.test") as tls:
        status, _, body = exchange(tls, get("/acme/app/main/README.md", "raw.ghes.acme.test"))
    assert status == 200 and body.startswith(b"# app")
    with ctx.wrap_socket(tunnel(port, "uploads.ghes.acme.test:443"),
                         server_hostname="uploads.ghes.acme.test") as tls:
        status, _, body = exchange(tls, get("/x", "uploads.ghes.acme.test"))
    assert status == 501 and "does not serve uploads.ghes.acme.test" in body.decode()


def test_handshake_failures_in_a_tunnel_go_to_the_target_owner(
        served: tuple[Proc, dict[str, Path]]) -> None:
    proc, ws = served
    port = proxy_port(proc)
    for target in (f"{VENDOR}:443", "ghes.acme.test:443"):
        with tunnel(port, target) as raw:  # the client gives up mid-handshake
            raw.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")
    with pytest.raises(ssl.SSLCertVerificationError):  # one that does not trust the CA
        ssl.create_default_context().wrap_socket(tunnel(port, f"{VENDOR}:443"),
                                                 server_hostname=VENDOR)
    httpx.post(proc.endpoints["control"] + "/__admin/flush")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        mocks = [e["data"] for e in journal_events(ws, "mocks.tls.handshake_failed")
                 if e["data"].get("listener") == "proxy"]
        ghes = journal_events(ws, "ghes.tls.handshake_failed")
        if len(mocks) >= 2 and ghes:
            break
        time.sleep(0.1)
    assert {(m["mock"], m["target"], m["reason"].split(" (")[0]) for m in mocks} == {
        ("vendor", f"{VENDOR}:443", "the client closed the connection during the handshake"),
        ("vendor", f"{VENDOR}:443", "the client does not trust the environment CA")}
    assert ghes[0]["entity"] == "ghes/tls_failures/1"
    assert ghes[0]["data"]["target"] == "ghes.acme.test:443"


# ------------------------------------------------------------------------- real clients


def run(proc: Proc, *cmd: str, java: bool = False) -> subprocess.CompletedProcess[str]:
    """``cmd`` under ``mockyard serve exec`` (no flags or code in the client)."""
    flags = ["--java"] if java else []
    return subprocess.run([sys.executable, "-m", "mockyard.serve", "exec", "--control",
                           proc.endpoints["control"], *flags, "--", *cmd], env=CLEAN,
                          capture_output=True, text=True, timeout=120)


URLS = [(f"https://{VENDOR}/v1/ping", '"pong"'), (f"http://{VENDOR}/v1/ping", '"pong"'),
        ("https://nobody.vendor.test/x", "no mock claims host 'nobody.vendor.test'")]

PY = """
import sys
lib, url = sys.argv[1], sys.argv[2]
if lib == "urllib":
    import urllib.request, urllib.error
    try:
        print(urllib.request.urlopen(url, timeout=10).read().decode())
    except urllib.error.HTTPError as e:
        print(e.read().decode())
else:
    mod = __import__(lib)
    print(mod.get(url, timeout=10).text)
"""

NODE = """
const r = await fetch(process.argv[2]);
console.log(await r.text());
"""

JAVA = """
import java.net.URI;
import java.net.http.*;
public class Client {
    public static void main(String[] a) throws Exception {
        var r = HttpClient.newHttpClient().send(HttpRequest.newBuilder(URI.create(a[0])).build(),
                                                HttpResponse.BodyHandlers.ofString());
        System.out.println(r.body());
    }
}
"""


def _check_all(proc: Proc, make: Any, **kw: Any) -> None:
    for url, expected in URLS:
        res = run(proc, *make(url), **kw)
        assert expected in res.stdout, (url, res.stdout, res.stderr[-2000:])


def test_curl(served: tuple[Proc, dict[str, Path]]) -> None:
    curl = shutil.which("curl")
    assert curl, "curl is expected on PATH (CLAUDE.md)"
    _check_all(served[0], lambda url: [curl, "-sS", url])


def test_git_clone_from_ghes_by_its_enterprise_hostname(served: tuple[Proc, dict[str, Path]],
                                                        tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git
    res = run(served[0], git, "clone", "-q", "https://ghes.acme.test/acme/app.git",
              str(tmp_path / "app"))
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "app" / ".git").is_dir()


@pytest.mark.parametrize("lib", ["urllib", "httpx", "requests"])
def test_python_clients(served: tuple[Proc, dict[str, Path]], tmp_path: Path,
                        lib: str) -> None:
    if lib == "requests":
        pytest.importorskip("requests", reason="requests is not installed in this venv")
    script = tmp_path / "client.py"
    script.write_text(PY)
    _check_all(served[0], lambda url: [sys.executable, str(script), lib, url])


def test_node_fetch(served: tuple[Proc, dict[str, Path]], tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    script = tmp_path / "client.mjs"
    script.write_text(NODE)
    _check_all(served[0], lambda url: [node, str(script), url])


def test_java_httpclient(served: tuple[Proc, dict[str, Path]], tmp_path: Path) -> None:
    java = shutil.which("java")
    if java is None or subprocess.run([java, "-version"], capture_output=True).returncode:
        pytest.skip("no working java on PATH")
    script = tmp_path / "Client.java"
    script.write_text(JAVA)
    _check_all(served[0], lambda url: [java, str(script), url], java=True)


def test_exec_without_a_serve_is_a_clear_error() -> None:
    res = subprocess.run([sys.executable, "-m", "mockyard.serve", "exec", "--control",
                          "http://127.0.0.1:9", "--", "true"], capture_output=True, text=True,
                         env=CLEAN, timeout=60)
    assert res.returncode == 3
    assert "no `mockyard serve all` answers at http://127.0.0.1:9" in res.stderr
    assert "hint: start one" in res.stderr


def test_exit_code_is_the_commands(served: tuple[Proc, dict[str, Path]]) -> None:
    assert run(served[0], "sh", "-c", "exit 7").returncode == 7


def test_idle_tunnel_does_not_hold_shutdown(tmp_path: Path) -> None:
    ws, _ = workspace(tmp_path)
    proc = serve_all(ws, tmp_path)
    ctx = ssl.create_default_context(cafile=proc.endpoints["ca"])
    idle = ctx.wrap_socket(tunnel(proxy_port(proc), f"{VENDOR}:443"), server_hostname=VENDOR)
    assert exchange(idle, get("/v1/ping", VENDOR))[0] == 200  # kept alive, then idle
    half = socket.create_connection(("127.0.0.1", proxy_port(proc)))
    half.sendall(b"CONNECT half.test:443 HTTP/1.1\r\n")  # a head that never completes
    started = time.monotonic()
    proc.popen.send_signal(signal.SIGTERM)
    assert proc.popen.wait(15) == 0
    took = time.monotonic() - started
    idle.close()
    half.close()
    # the 1 s close_notify wait; uvicorn's graceful timeout (2 s) would otherwise be reached
    assert took < 1.9, took


@pytest.mark.parametrize("backend", ["local", "attach"])
def test_yard_env_and_mocks_ca_and_proxy(served: tuple[Proc, dict[str, Path]], tmp_path: Path,
                                         backend: str) -> None:
    """`yard.env()` is what `serve exec` sets (one implementation), for the local backend
    (the endpoints file) and the attach backend (control's /__admin/info)."""
    from mockyard.serve.localenv import Served, app_env
    from mockyard.testing.backend import Endpoints, endpoints_from_control
    from mockyard.testing.yard import Yard, YardSession

    proc = served[0]
    ep = (Endpoints(control=proc.endpoints["control"],
                    components=dict(proc.endpoints["components"]), info=proc.endpoints)
          if backend == "local" else endpoints_from_control(proc.endpoints["control"]))
    session = YardSession(ep)
    try:
        yard = Yard(session, "test-yard-env")
        assert yard.mocks.ca_file == Path(proc.endpoints["ca"])
        assert yard.mocks.proxy_url == proc.endpoints["proxy"]
        env = yard.env()
        expected = app_env(Served.from_info(proc.endpoints), dict(os.environ))
        assert {k: env[k] for k in expected} == expected
        script = tmp_path / "client.py"
        script.write_text(PY)
        res = subprocess.run([sys.executable, str(script), "urllib", f"https://{VENDOR}/v1/ping"],
                             env=env, capture_output=True, text=True, timeout=60)
        assert '"pong"' in res.stdout, res.stderr
    finally:
        session.close()
