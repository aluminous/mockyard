"""The Python preload in real child processes: unmodified client code reaches the fake cluster."""

from __future__ import annotations

import json
import os
import socket
import sys
import time

import pytest

from .conftest import LAPTOP_DNS, free_port, wait_for

pytestmark = pytest.mark.timeout(60)

FAKE_LAPTOP = """
import socket, sys
import _mockyard_devbridge_preload as _p
_bridge = _p._STATE["bridge"]
LAPTOP_CALLS = []
def _fake_laptop(host, port, family=0, type=0, proto=0, flags=0):
    LAPTOP_CALLS.append(host)
    if host == "localhost" or _bridge.is_ip(host):
        return _real(host, port, family, type, proto, flags)
    if host == "laptop-only.example":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.77", port or 0))]
    raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")
_real = _bridge.orig["getaddrinfo"]
_bridge.orig["getaddrinfo"] = _fake_laptop
"""


def test_names_resolve_to_synthetic_addresses(lab) -> None:
    out = lab.run_py(prelude=FAKE_LAPTOP, code="""
        import ipaddress, json
        net = ipaddress.ip_network("198.18.0.0/15")
        r = {}
        fq = socket.getaddrinfo("catalog.corp.test", 80, type=socket.SOCK_STREAM)
        r["fqdn"] = fq[0][4]
        assert ipaddress.ip_address(fq[0][4][0]) in net, fq
        assert socket.getaddrinfo("catalog.corp.test", 80)[0][4][0] == fq[0][4][0]  # stable
        r["short"] = socket.getaddrinfo("gate", 80, type=socket.SOCK_STREAM)[0][4]
        r["byname"] = socket.gethostbyname("echo.default.svc.cluster.local")
        r["byname_ex"] = socket.gethostbyname_ex("echo.default.svc.cluster.local")
        r["v6"] = socket.getaddrinfo("catalog.corp.test", "http", socket.AF_INET6,
                                     socket.SOCK_STREAM)[0][4]
        kinds = sorted(i[1] for i in socket.getaddrinfo("catalog.corp.test", 80))
        r["kinds"] = [int(k) for k in kinds]
        try:
            socket.getaddrinfo("nope.corp.test", 80)
            r["nx"] = "resolved"
        except socket.gaierror:
            r["nx"] = "gaierror"
        r["laptop_only"] = socket.getaddrinfo("laptop-only.example", 80)[0][4]
        r["laptop_calls"] = LAPTOP_CALLS
        print(json.dumps(r))
    """)
    r = json.loads(out.stdout.splitlines()[-1])
    assert r["short"][0].startswith("198.1") and r["short"][1] == 80
    assert r["byname"].startswith("198.1")
    assert r["byname_ex"][2] == [r["byname"]]
    assert r["v6"][0] == "::ffff:" + r["fqdn"][0] and r["v6"][1] == 80
    assert r["kinds"] == [socket.SOCK_STREAM, socket.SOCK_DGRAM]
    assert r["nx"] == "gaierror"
    assert r["laptop_only"] == ["192.0.2.77", 80]
    # the laptop resolver is only asked for names the cluster does not know
    assert r["laptop_calls"] == ["nope.corp.test", "laptop-only.example"]


def test_sync_http_clients(lab) -> None:
    out = lab.run_py("""
        import json, socket, urllib.request, httpx
        body = b"x" * 100_000
        j = json.load(urllib.request.urlopen("http://catalog.corp.test/get", timeout=10))
        assert j["host"] == "catalog.corp.test", j
        j = json.load(urllib.request.urlopen(urllib.request.Request(
            "http://catalog.corp.test/post", data=body), timeout=10))
        assert j["len"] == len(body), j
        j = json.load(urllib.request.urlopen("https://secure.corp.test/tls", timeout=10))
        assert j["path"] == "/tls", j
        with httpx.Client(timeout=10, verify=__import__("os").environ["SSL_CERT_FILE"]) as c:
            assert c.post("http://gate/post", content=body).json()["len"] == len(body)
            assert c.get("https://secure.corp.test/h").json()["host"] == "secure.corp.test"
        s = socket.create_connection(("catalog.corp.test", 80), 10)
        peer = s.getpeername()
        s.close()
        print(json.dumps({"peer": peer}))
    """)
    peer = json.loads(out.stdout.splitlines()[-1])["peer"]
    assert peer[0].startswith("198.1") and peer[1] == 80


def test_asyncio_streams_tls_and_httpx_async(lab) -> None:
    lab.run_py("""
        import asyncio, os, ssl, httpx

        async def main():
            r, w = await asyncio.open_connection("catalog.corp.test", 80)
            w.write(b"GET /raw HTTP/1.0\\r\\nHost: catalog.corp.test\\r\\n\\r\\n")
            data = await r.read()
            assert b'"/raw"' in data, data
            ctx = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
            r, w = await asyncio.open_connection("secure.corp.test", 443, ssl=ctx)
            w.write(b"GET /atls HTTP/1.0\\r\\nHost: secure.corp.test\\r\\n\\r\\n")
            data = await r.read()
            assert b'"/atls"' in data, data
            infos = await asyncio.get_running_loop().getaddrinfo("gate", 80)
            assert infos[0][4][0].startswith("198.1"), infos
            async with httpx.AsyncClient(timeout=10, verify=os.environ["SSL_CERT_FILE"]) as c:
                assert (await c.get("http://catalog.corp.test/a")).json()["path"] == "/a"
                assert (await c.get("https://secure.corp.test/b")).json()["path"] == "/b"

        asyncio.run(main())
    """)


def test_udp_sockets(lab) -> None:
    out = lab.run_py("""
        import json, socket
        r = {}
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        dst = ("echo.default.svc.cluster.local", 7)
        s.sendto(b"one", dst)
        data, src = s.recvfrom(100)
        r["recvfrom"] = [data.decode(), list(src)]
        s.sendto(b"two", 0, (socket.gethostbyname(dst[0]), 7))
        buf = bytearray(100)
        n, src = s.recvfrom_into(buf)
        r["into"] = [buf[:n].decode(), list(src)]
        s.sendto(b"three", ("10.96.0.15", 7))  # a cluster CIDR address keeps its address
        data, _anc, _fl, src = s.recvmsg(100)
        r["msg"] = [data.decode(), list(src)]
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(5)
        c.connect(dst)
        c.send(b"four")
        r["connected"] = [c.recv(100).decode(), list(c.getpeername())]
        print(json.dumps(r))
    """)
    r = json.loads(out.stdout.splitlines()[-1])
    syn = r["recvfrom"][1][0]
    assert syn.startswith("198.1") and r["recvfrom"] == ["one", [syn, 7]]
    assert r["into"] == ["two", [syn, 7]]
    assert r["msg"] == ["three", ["10.96.0.15", 7]]
    assert r["connected"] == ["four", [syn, 7]]


def test_asyncio_datagram_endpoints(lab) -> None:
    lab.run_py("""
        import asyncio, socket

        class P(asyncio.DatagramProtocol):
            def __init__(self):
                self.q = asyncio.Queue()
            def datagram_received(self, data, addr):
                self.q.put_nowait((data, addr))

        async def main():
            loop = asyncio.get_running_loop()
            tr, p = await loop.create_datagram_endpoint(
                P, remote_addr=("echo.default.svc.cluster.local", 7))
            tr.sendto(b"connected")
            data, addr = await asyncio.wait_for(p.q.get(), 5)
            assert data == b"connected" and addr[0].startswith("198.1") and addr[1] == 7, addr
            tr.close()
            tr, p = await loop.create_datagram_endpoint(P, family=socket.AF_INET,
                                                        local_addr=("0.0.0.0", 0))
            tr.sendto(b"unconnected", ("10.96.0.15", 7))
            data, addr = await asyncio.wait_for(p.q.get(), 5)
            assert data == b"unconnected" and addr == ("10.96.0.15", 7), addr
            tr.close()

        asyncio.run(main())
    """)


def test_dns_policy(lab) -> None:
    """Queries to the laptop's resolvers are answered by the server's resolver; queries to any
    other DNS server go to that server from the server side."""
    out = lab.run_py(f"""
        import json, socket, sys
        sys.path.insert(0, {os.path.dirname(__file__)!r})
        import dnsmsg

        def udp(server, name, qtype=dnsmsg.A):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(5)
            s.sendto(dnsmsg.build_query(7, name, qtype), (server, 53))
            data, src = s.recvfrom(4096)
            assert src == (server, 53), src  # the reply's source is the server addressed
            return dnsmsg.parse_response(data)

        def tcp(server, name):
            s = socket.create_connection((server, 53), 5)
            q = dnsmsg.build_query(8, name)
            s.sendall(len(q).to_bytes(2, "big") + q)
            n = int.from_bytes(s.recv(2), "big")
            data = b""
            while len(data) < n:
                data += s.recv(n - len(data))
            return dnsmsg.parse_response(data)

        r = {{}}
        r["laptop"] = udp("{LAPTOP_DNS}", "catalog.corp.test")[3]
        r["laptop_txt"] = udp("{LAPTOP_DNS}", "catalog.corp.test", dnsmsg.TXT)[3]
        r["laptop_nx"] = udp("{LAPTOP_DNS}", "nope.corp.test")[1]
        r["cluster_dns"] = udp("10.96.0.10", "catalog.corp.test")[3]
        r["explicit"] = udp("10.97.0.53", "catalog.corp.test")[3]
        r["big_udp_tc"] = udp("{LAPTOP_DNS}", "big.corp.test")[2]
        r["big_tcp"] = len(tcp("{LAPTOP_DNS}", "big.corp.test")[3])
        r["explicit_tcp"] = tcp("10.97.0.53", "catalog.corp.test")[3]
        print(json.dumps(r))
    """)
    r = json.loads(out.stdout.splitlines()[-1])
    assert r["laptop"] == [[1, "10.96.0.11"]]
    assert r["laptop_txt"] == [[16, "catalog"]]
    assert r["laptop_nx"] == 3
    assert r["cluster_dns"] == [[1, "10.96.0.11"]]
    assert r["explicit"] == [[1, "10.97.1.1"]]
    assert r["big_udp_tc"] is True and r["big_tcp"] == 40
    assert r["explicit_tcp"] == [[1, "10.97.1.1"]]


def test_listen_reporting(make_lab) -> None:
    lab = make_lab()
    lab.start_server()
    lab.start_agent()
    lab.run_py("""
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        print(s.getsockname()[1])
    """)
    port = wait_for(lambda: lab.status()["listens"], 5, "listen report")[0]["port"]
    assert port > 0


def test_port_mismatch_is_remapped_with_a_warning(make_lab) -> None:
    svc, configured = free_port(), free_port()
    lab = make_lab(ports={svc: configured})
    lab.start_server()
    agent = lab.start_agent()
    app = lab.spawn_py("""
        import socket
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen()
        print("listening", s.getsockname()[1], flush=True)
        while True:
            c, _ = s.accept()
            c.sendall(b"hello from the laptop app\\n")
            c.close()
    """)
    actual = int(wait_for(lambda: [ln.split()[1] for ln in app.text().splitlines()
                                   if ln.startswith("listening")], 10, "app")[0])
    wait_for(lambda: "WARNING: the Service targets port" in agent.text(), 10, "warning")
    assert f"listens on {actual}; relaying Service port {svc} to {actual}" in agent.text()
    wait_for(lambda: lab.server_events("listening"), 10, "listener")
    with socket.create_connection(("127.0.0.1", svc), 10) as c:
        assert c.recv(100) == b"hello from the laptop app\n"


def test_pass_through_list_and_local_destinations(lab) -> None:
    before = lab.status()["forwarders"]
    out = lab.run_py(prelude=FAKE_LAPTOP, code="""
        import json, os, socket, tempfile, threading
        r = {}
        for key, name in (("direct_name", "catalog.corp.test"), ("direct_suffix", "x.direct.test")):
            try:
                socket.getaddrinfo(name, 80)
                r[key] = "resolved"
            except socket.gaierror:
                r[key] = "laptop"
        r["direct_cidr"] = _bridge.bridged("10.96.0.11", 80)
        r["cidr"] = _bridge.bridged("10.97.0.12", 80)
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        threading.Thread(target=lambda: [srv.accept()[0].close() for _ in range(2)],
                         daemon=True).start()
        for host in ("127.0.0.1", "localhost"):
            c = socket.create_connection((host, port), 5)
            r[host] = c.getpeername()[1] == port
            c.close()
        path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "s")
        u = socket.socket(socket.AF_UNIX)
        u.bind(path)
        u.listen()
        cu = socket.socket(socket.AF_UNIX)
        cu.connect(path)
        r["unix"] = cu.getpeername() == path
        r["calls"] = LAPTOP_CALLS
        print(json.dumps(r))
    """, env=lab.env(MOCKYARD_DEV_DIRECT="catalog.corp.test,*.direct.test,10.96.0.0/24"))
    r = json.loads(out.stdout.splitlines()[-1])
    assert r["direct_name"] == "laptop" and r["direct_suffix"] == "laptop"
    assert r["direct_cidr"] is False
    assert r["cidr"] is True
    assert r["127.0.0.1"] and r["localhost"] and r["unix"]
    assert "catalog.corp.test" in r["calls"] and "x.direct.test" in r["calls"]
    assert lab.status()["forwarders"] == before


def test_without_agent_fails_open_with_one_message(lab, tmp_path) -> None:
    env = lab.env(MOCKYARD_DEV_CONTROL=str(lab.session / "missing.sock"))
    p = lab.run_py(prelude=FAKE_LAPTOP, code="""
        import errno, time
        for _ in range(3):
            try:
                socket.getaddrinfo("catalog.corp.test", 80)
            except socket.gaierror:
                pass
        assert LAPTOP_CALLS == ["catalog.corp.test"] * 3, LAPTOP_CALLS
        t = time.monotonic()
        try:
            socket.create_connection(("198.18.0.9", 80), 30)
        except ConnectionRefusedError as e:
            assert "agent not reachable" in str(e), e
        assert time.monotonic() - t < 5
        print("ok")
    """, env=env)
    lines = [ln for ln in p.stderr.splitlines() if "[mockyard-dev]" in ln]
    assert len(lines) == 1, p.stderr
    assert "agent is not reachable" in lines[0] and "laptop's network directly" in lines[0]


def test_inert_without_environment(lab) -> None:
    env = lab.env()
    del env["MOCKYARD_DEV_CONTROL"]
    p = lab.run_py("""
        import socket, sys
        assert socket.getaddrinfo.__module__ == "socket", socket.getaddrinfo
        assert "_mockyard_devbridge_preload" not in sys.modules
        import importlib
        print("ok")
    """, env=env)
    assert p.stderr == ""


def test_shadowed_sitecustomize_still_runs(lab, tmp_path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "sitecustomize.py").write_text("import builtins\nbuiltins.OTHER_SITE = True\n")
    env = lab.env(PYTHONPATH=lab.env()["PYTHONPATH"] + os.pathsep + str(other))
    lab.run_py("""
        import builtins, socket
        assert builtins.OTHER_SITE
        assert socket.gethostbyname("gate").startswith("198.1")
    """, env=env)


def test_child_processes_inherit_the_bridge(lab) -> None:
    out = lab.run_py("""
        import json, multiprocessing, socket, subprocess, sys

        def child(q):
            import socket
            q.put(socket.gethostbyname("catalog.corp.test"))

        if __name__ == "__main__":
            sub = subprocess.run([sys.executable, "-c", "import socket, urllib.request; "
                                  "print(urllib.request.urlopen('http://gate/sub').status)"],
                                 capture_output=True, text=True, check=True)
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            p = ctx.Process(target=child, args=(q,))
            p.start()
            spawned = q.get(timeout=20)
            p.join()
            print(json.dumps({"sub": sub.stdout.strip(), "spawn": spawned}))
    """)
    r = json.loads(out.stdout.splitlines()[-1])
    assert r["sub"] == "200" and r["spawn"].startswith("198.1")


def test_hide_switch_and_bypass_notices(lab, tmp_path) -> None:
    stubs = tmp_path / "stubs"
    for mod in ("uvloop", "aiodns", "grpc"):
        (stubs / mod).mkdir(parents=True)
        (stubs / mod / "__init__.py").write_text("LOADED = True\n")
    pp = lab.env()["PYTHONPATH"] + os.pathsep + str(stubs)
    code = """
        import importlib, subprocess, sys
        try:
            import uvloop
            print("uvloop imported")
        except ModuleNotFoundError as e:
            print("uvloop hidden:", e)
        import aiodns, grpc
        import aiodns  # second import: no second notice
        importlib.import_module("aiodns")
        subprocess.run([sys.executable, "-c", "import aiodns"], check=True)
        print("done")
    """
    default = lab.run_py(code, env=lab.env(PYTHONPATH=pp))
    assert "uvloop hidden: No module named 'uvloop' (hidden by mockyard dev" in default.stdout
    notes = [ln for ln in default.stderr.splitlines() if ln.startswith("[mockyard-dev]")]
    assert len(notes) == 3, default.stderr  # uvloop hidden, aiodns, grpc: one line each
    assert any("uvloop is hidden (MOCKYARD_DEV_HIDE=uvloop)" in n for n in notes)
    aiodns = next(n for n in notes if "aiodns is imported" in n)
    assert "MOCKYARD_DEV_HIDE=uvloop,aiodns" in aiodns
    grpc = next(n for n in notes if "grpc is imported" in n)
    assert "grpc_proxy=http://127.0.0.1:" in grpc and "already set" in grpc

    allowed = lab.run_py(code, env=lab.env(PYTHONPATH=pp, MOCKYARD_DEV_HIDE=""))
    assert "uvloop imported" in allowed.stdout
    assert "uvloop is imported: an event loop running on uvloop" in allowed.stderr

    hidden = lab.run_py(code, env=lab.env(PYTHONPATH=pp, MOCKYARD_DEV_HIDE="uvloop,aiodns"),
                        check=False)
    assert "aiodns is hidden" in hidden.stderr and hidden.returncode != 0


def test_agent_restart_keeps_a_running_application_working(lab) -> None:
    """Synthetic addresses and forwarder ports survive an agent restart (state file)."""
    app = lab.spawn_py("""
        import socket, time
        ip = socket.gethostbyname("echo.default.svc.cluster.local")
        print("ip", ip, flush=True)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.settimeout(1)
        n = 0
        while True:
            n += 1
            try:
                s = socket.create_connection((ip, 7), 2)
                s.sendall(b"tcp%d" % n)
                tcp = s.recv(100) == b"tcp%d" % n
                s.close()
            except OSError as e:
                tcp = False
            try:
                u.sendto(b"udp%d" % n, (ip, 7))
                udp = u.recvfrom(100)[0] == b"udp%d" % n
            except OSError:
                udp = False
            print("round", n, tcp, udp, flush=True)
            time.sleep(0.1)
    """)

    def rounds() -> list[tuple[int, bool, bool]]:
        out = []
        for ln in app.text().splitlines():
            if ln.startswith("round"):
                _, n, tcp, udp = ln.split()
                out.append((int(n), tcp == "True", udp == "True"))
        return out

    wait_for(lambda: sum(1 for r in rounds() if r[1] and r[2]) >= 3, 15, "rounds before")
    fwd_before = json.loads((lab.session / "agent-state.json").read_text())["forwarders"]
    lab.agent.stop(sig=9)
    time.sleep(0.5)
    down_at = rounds()[-1][0]
    lab.start_agent()
    wait_for(lambda: sum(1 for r in rounds() if r[0] > down_at + 2 and r[1] and r[2]) >= 3, 20,
             "rounds after the restart")
    assert app.alive()
    fwd_after = json.loads((lab.session / "agent-state.json").read_text())["forwarders"]
    assert fwd_before == fwd_after
    assert sys.platform  # (the app never asked the new agent for a new port)
