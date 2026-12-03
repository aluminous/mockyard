"""HTTPS listeners of `mockyard serve` (serve/tls.py, core/ca.py, docs/tls.md), against real
`serve all` / `serve mocks` processes and real TLS clients."""

from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard.cli import main

from .conftest import Proc, free_base, free_port, make_workspace, spawn, wait_healthy

pytestmark = pytest.mark.timeout(120)

VENDOR_PY = """
from mockyard.mocks import Mock
mock = Mock("vendor")

@mock.get("/v1/ping")
async def ping(request):
    return {"pong": True}
"""


def https(port: int, sni: str | None, path: str, ca: Path | None, *,
          host: str | None = None) -> tuple[int, dict[str, str], bytes]:
    """One GET over TLS to 127.0.0.1:port with ``sni`` as the server name (verified against
    ``ca``; ``ca=None``: the default trust store, which does not hold the environment CA)."""
    ctx = ssl.create_default_context(cafile=str(ca) if ca else None)
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw, \
            ctx.wrap_socket(raw, server_hostname=sni or "127.0.0.1") as tls:
        tls.sendall(f"GET {path} HTTP/1.1\r\nHost: {host or sni}\r\nConnection: close\r\n\r\n"
                    .encode())
        data = b""
        while chunk := tls.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = {k.lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
    return int(lines[0].split()[1]), headers, body


def workspace(root: Path) -> tuple[dict[str, Path], int]:
    ws = make_workspace(root)
    tls_port = free_port()
    vendor = ws["mocks"] / "vendor"
    vendor.mkdir()
    (vendor / "mock.yaml").write_text(
        f"name: vendor\nhostnames: [api.vendor.test, 'https://secure.vendor.test:{tls_port}']\n")
    (vendor / "mock.py").write_text(VENDOR_PY)
    spin = ws["config"] / "spinnaker"
    spin.mkdir()
    (spin / "spinnaker.yaml").write_text("timing: {scale: 0.01}\n")
    return ws, tls_port


def serve_all(ws: dict[str, Path], workdir: Path, *extra: str) -> Proc:
    proc = spawn("all", ["all", "--config", str(ws["config"]), "--state", str(ws["state"]),
                         "--mocks", str(ws["mocks"]), "--data", str(ws["data"]),
                         "--port-base", "0", *extra], workdir)
    wait_healthy(proc.wait_started()["control"])
    return proc


def port_of(url: str) -> int:
    return int(url.rsplit(":", 1)[1])


def journal_events(ws: dict[str, Path], kind: str) -> list[dict[str, Any]]:
    path = ws["data"] / "journal.jsonl"
    return [e for line in path.read_text().splitlines() if (e := json.loads(line))["kind"] == kind]


def test_serve_all_https_for_mocks_ghes_and_gate(tmp_path: Path,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    ws, tls_port = workspace(tmp_path)
    proc = serve_all(ws, tmp_path)
    try:
        ep = proc.endpoints
        ca = Path(ep["ca"])
        assert ca == ws["data"] / "ca" / "ca.pem" and Path(ep["ca_bundle"]).is_file()
        assert (ws["data"] / "ca" / "ca-key.pem").stat().st_mode & 0o777 == 0o600
        assert set(ep["https"]) == {"ghes", "mocks", "spinnaker"}
        mocks = port_of(ep["https"]["mocks"])
        fingerprint = ep["ca_fingerprint"]

        # a mock that only claims a hostname answers HTTPS for it, verified against ca.pem
        status, _, body = https(mocks, "api.vendor.test", "/v1/ping", ca)
        assert status == 200 and json.loads(body) == {"pong": True}
        # an unclaimed name still completes the handshake and gets the 501 with its hint
        status, _, body = https(mocks, "nobody.vendor.test", "/x", ca)
        assert status == 501 and "no mock claims host 'nobody.vendor.test'" in body.decode()
        # `https://host:port` claims a TLS port
        status, _, body = https(tls_port, "secure.vendor.test", "/v1/ping", ca)
        assert status == 200
        # the plain HTTP listener still answers the same name
        plain = httpx.get(ep["components"]["mocks"] + "/v1/ping",
                          headers={"Host": "api.vendor.test"})
        assert plain.status_code == 200

        calls = httpx.get(ep["components"]["mocks"] + "/__mocks/calls",
                          params={"mock": "vendor"}).json()["calls"]
        assert [(c["scheme"], c.get("tls", {}).get("sni")) for c in calls] == [
            ("https", "api.vendor.test"), ("https", "secure.vendor.test"), ("http", None)]
        assert calls[0]["tls"]["version"] == "TLSv1.3"
        assert calls[0]["request"]["url"] == "https://api.vendor.test/v1/ping"
        capsys.readouterr()
        assert main(["calls", "vendor", "--control", ep["control"]]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert lines[0].endswith("  https") and not lines[2].endswith("https"), lines

        # GHES: API URLs follow the request's scheme; git clone over TLS
        ghes = port_of(ep["https"]["ghes"])
        status, _, body = https(ghes, "localhost", "/api/v3/repos/acme/app", ca,
                                host=f"localhost:{ghes}")
        repo = json.loads(body)
        assert status == 200
        assert repo["url"] == f"https://localhost:{ghes}/api/v3/repos/acme/app"
        assert repo["clone_url"] == f"https://localhost:{ghes}/acme/app.git"
        git = shutil.which("git")
        assert git is not None
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        res = subprocess.run([git, "clone", "-q", repo["clone_url"], str(tmp_path / "clone")],
                             env={**env, "GIT_SSL_CAINFO": str(ca), "GIT_TERMINAL_PROMPT": "0"},
                             capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        assert (tmp_path / "clone" / ".git").is_dir()
        ghes_calls = httpx.get(ep["components"]["ghes"] + "/__ghes/calls").json()["calls"]
        assert any(c["scheme"] == "https" and c["tls"]["sni"] == "localhost"
                   for c in ghes_calls)

        # Gate answers over HTTPS too
        gate = port_of(ep["https"]["spinnaker"])
        status, _, _ = https(gate, "gate", "/healthz", ca)
        assert status == 200

        # a client that does not trust the CA (sends an alert) and one that just closes
        with pytest.raises(ssl.SSLCertVerificationError):
            https(mocks, "api.vendor.test", "/v1/ping", None)
        with socket.create_connection(("127.0.0.1", mocks)) as raw:
            raw.sendall(b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03")  # half a ClientHello
        httpx.post(ep["control"] + "/__admin/flush")
        failures = httpx.get(ep["components"]["mocks"] + "/__mocks/calls").json()["tls_failures"]
        reasons = {f["mock"]: f["reason"] for f in failures}
        assert reasons["vendor"] == "the client does not trust the environment CA"
        assert reasons["_unclaimed"].startswith("the client closed the connection")
        events = journal_events(ws, "mocks.tls.handshake_failed")
        assert [e["entity"] for e in events] == ["mocks/vendor/tls_failures/1",
                                                 "mocks/_unclaimed/tls_failures/1"]
        assert events[0]["data"]["sni"] == "api.vendor.test"
        assert any(line.get("msg") == "TLS handshake failed" and line.get("sni") ==
                   "api.vendor.test" for line in proc.log_lines())

        # `calls --expect-none` fails on the handshake failure, with or without calls
        assert main(["calls", "vendor", "--expect-none", "--control", ep["control"]]) == 1
        httpx.post(ep["control"] + "/__admin/reset").raise_for_status()
        assert main(["calls", "vendor", "--expect-none", "--control", ep["control"]]) == 0
    finally:
        assert proc.terminate() == 0

    # the CA is reused across a restart: applications keep trusting it
    proc = serve_all(ws, tmp_path)
    try:
        assert proc.endpoints["ca_fingerprint"] == fingerprint
        status, _, _ = https(port_of(proc.endpoints["https"]["mocks"]), "api.vendor.test",
                             "/v1/ping", Path(proc.endpoints["ca"]))
        assert status == 200
    finally:
        assert proc.terminate() == 0


def test_expect_none_since_a_mark_counts_tls_failures(tmp_path: Path,
                                                      capsys: pytest.CaptureFixture[str]
                                                      ) -> None:
    ws, _ = workspace(tmp_path)
    proc = serve_all(ws, tmp_path)
    try:
        ep = proc.endpoints
        ctl = ["--control", ep["control"]]
        assert main(["mark", *ctl]) == 0
        mark = capsys.readouterr().out.strip()
        assert main(["calls", "vendor", "--expect-none", "--since", mark, *ctl]) == 0
        with pytest.raises(ssl.SSLCertVerificationError):
            https(port_of(ep["https"]["mocks"]), "api.vendor.test", "/v1/ping", None)
        capsys.readouterr()
        assert main(["calls", "vendor", "--expect-none", "--since", mark, *ctl]) == 1
        out = capsys.readouterr().out
        assert "TLS handshake failed for api.vendor.test" in out and "1 TLS handshake" in out
    finally:
        assert proc.terminate() == 0


def test_single_port_has_an_https_twin(tmp_path: Path) -> None:
    ws, _ = workspace(tmp_path)
    port = free_base()
    proc = spawn("single", ["all", "--config", str(ws["config"]), "--state", str(ws["state"]),
                            "--mocks", str(ws["mocks"]), "--data", str(ws["data"]),
                            "--port-base", str(port), "--single-port"], tmp_path)
    try:
        ep = proc.wait_started()
        assert set(ep["https"].values()) == {f"https://127.0.0.1:{port + 100}"}
        status, _, _ = https(port + 100, "api.vendor.test", "/v1/ping", Path(ep["ca"]))
        assert status == 200
    finally:
        assert proc.terminate() == 0


def test_component_with_a_provided_ca(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    from mockyard.core.ca import load_or_create

    mine = tmp_path / "corp-ca"
    fingerprint = load_or_create(mine).fingerprint
    proc = spawn("mocks", ["mocks", "--dir", str(ws["mocks"]), "--control",
                           f"http://127.0.0.1:{free_port()}", "--port", "0",
                           "--data", str(ws["data"] / "mocks"), "--ca-dir", str(mine),
                           "--drain-timeout", "0.3"], tmp_path)
    try:
        ep = proc.wait_started()
        assert ep["ca"] == str(mine / "ca.pem") and ep["ca_fingerprint"] == fingerprint
        assert Path(ep["ca_bundle"]) == ws["data"] / "ca" / "ca-bundle.pem"
        assert not (ws["data"] / "ca" / "ca-key.pem").exists()
        status, _, _ = https(port_of(ep["https"]["mocks"]), "items.corp.test", "/nope",
                             mine / "ca.pem")
        assert status == 501
    finally:
        assert proc.terminate() == 0


def test_a_bad_provided_ca_is_a_clear_error(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    (tmp_path / "empty").mkdir()
    proc = spawn("mocks", ["mocks", "--dir", str(ws["mocks"]), "--control",
                           "http://127.0.0.1:1", "--port", "0", "--data", str(ws["data"]),
                           "--ca-dir", str(tmp_path / "empty")], tmp_path)
    assert proc.popen.wait(30) != 0
    assert "--ca-dir" in proc.log.read_text() and "ca.pem is missing" in proc.log.read_text()
