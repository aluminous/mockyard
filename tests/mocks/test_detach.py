"""`mockyard mock run --detach`: a host that keeps serving after the command returns."""

from __future__ import annotations

import json
import os
import signal
import socket
import time
from pathlib import Path

import httpx
import pytest

from mockyard.mocks.cli import main

from .conftest import free_base, write_mock


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def test_detach_returns_once_ready_reloads_refuses_a_second_and_pairs_with_stop(
        tmp_path: Path, capsys) -> None:
    mocks = tmp_path / "mocks"
    folder = write_mock(mocks, "real", stubs=[{"method": "GET", "path": "/ping",
                                               "response": {"json": {"pong": 1}}}])
    port = str(free_base())
    state = tmp_path / "state"
    started = time.monotonic()
    code, out = run_json(capsys, "run", "--detach", "--reload", "--poll", "0.1", "--dir",
                         str(mocks), "--port", port, "--state-dir", str(state))
    pid = out.get("pid", 0)
    try:
        assert code == 0, out
        assert time.monotonic() - started < 30
        url = f"http://127.0.0.1:{port}"
        assert out["url"] == url and out["mocks"] == ["real"] and out["reload"]
        assert out["stop"] == f"mockyard mock stop --port {port}"
        assert Path(out["log"]) == (state / f"host-{port}.log").resolve()
        assert (state / f"host-{port}.pid").read_text().strip() == str(pid)
        assert httpx.get(url + "/_/real/ping").json() == {"pong": 1}  # served after return

        # --reload works in the background
        (folder / "stubs.yaml").write_text(
            "stubs:\n  - {method: GET, path: /ping, response: {json: {pong: 2}}}\n")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if httpx.get(url + "/_/real/ping").json() == {"pong": 2}:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the detached host did not reload")

        # a second one on the same port is refused, naming the stop command
        code, again = run_json(capsys, "run", "--detach", "--dir", str(mocks), "--port", port,
                               "--state-dir", str(state))
        assert code == 1 and "already serves" in again["error"]
        assert f"mockyard mock stop --port {port}" in again["error"]

        code, stopped = run_json(capsys, "stop", "--port", port)
        assert code == 0 and stopped["stopped"]
        pid_file = state / f"host-{port}.pid"  # the host removes it as it exits
        deadline = time.monotonic() + 10
        while pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not pid_file.exists()
        assert (state / f"host-{port}.log").is_file()  # the log is kept
    finally:
        if pid:
            _kill(pid)


def test_detach_text_output_and_a_port_held_by_another_program(tmp_path: Path, capsys) -> None:
    mocks = tmp_path / "mocks"
    write_mock(mocks, "real", stubs=[{"method": "GET", "path": "/ping",
                                      "response": {"json": {}}}])
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        busy = str(other.getsockname()[1])
        capsys.readouterr()
        code = main(["run", "--detach", "--dir", str(mocks), "--port", busy, "--state-dir",
                     str(tmp_path / "state")])
        assert code == 1
        assert "in use by another program" in capsys.readouterr().err
    port = str(free_base())
    capsys.readouterr()
    code = main(["run", "--detach", "--dir", str(mocks), "--port", port, "--state-dir",
                 str(tmp_path / "state")])
    text = capsys.readouterr().out
    pid = int(text.split("(pid ", 1)[1].split(",", 1)[0]) if "(pid " in text else 0
    try:
        assert code == 0, text
        assert f"on http://127.0.0.1:{port} (pid {pid}, in the background)" in text
        assert "  log: " in text and f"  stop it: mockyard mock stop --port {port}" in text
    finally:
        if pid:
            assert main(["stop", "--port", port]) == 0
            _kill(pid)


def test_unknown_mock_fails_before_starting_anything(tmp_path: Path, capsys) -> None:
    write_mock(tmp_path / "mocks", "real", stubs=[])
    code, out = run_json(capsys, "run", "nope", "--detach", "--dir", str(tmp_path / "mocks"),
                         "--port", str(free_base()), "--state-dir", str(tmp_path / "state"))
    assert code == 2 and "no mock folder nope" in out["error"]
    assert not (tmp_path / "state").exists()


def test_run_serves_https_with_the_state_dir_ca(tmp_path: Path, capsys) -> None:
    import ssl

    mocks = tmp_path / "mocks"
    write_mock(mocks, "real", stubs=[{"method": "GET", "path": "/ping",
                                      "response": {"json": {"pong": 1}}}])
    base = free_base((0, 10, 101))  # not the default HTTPS port
    port, tls_port = str(base), base + 101
    code, out = run_json(capsys, "run", "--detach", "--dir", str(mocks), "--port", port,
                         "--https-port", str(tls_port), "--state-dir", str(tmp_path / "s"))
    try:
        assert code == 0, out
        assert out["https"] == f"https://127.0.0.1:{tls_port}"
        ctx = ssl.create_default_context(cafile=out["ca"])
        with socket.create_connection(("127.0.0.1", tls_port), timeout=10) as raw, \
                ctx.wrap_socket(raw, server_hostname="real") as tls:
            tls.sendall(b"GET /ping HTTP/1.1\r\nHost: real\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := tls.recv(65536):
                data += chunk
        assert data.startswith(b"HTTP/1.1 200") and b'{"pong": 1}' in data
        calls = httpx.get(f"http://127.0.0.1:{port}/__mocks/calls").json()["calls"]
        assert calls[0]["scheme"] == "https" and calls[0]["tls"]["sni"] == "real"
    finally:
        assert main(["stop", "--port", port]) == 0


def test_run_has_a_proxy_for_serve_exec_url(tmp_path: Path, capsys) -> None:
    import subprocess
    import sys

    mocks = tmp_path / "mocks"
    folder = write_mock(mocks, "real", stubs=[{"method": "GET", "path": "/ping",
                                               "response": {"json": {"pong": 1}}}])
    (folder / "mock.yaml").write_text("name: real\nhostnames: [api.real.test]\n")
    port = free_base((0, 11, 101))  # not the default ports
    code, out = run_json(capsys, "run", "--detach", "--dir", str(mocks), "--port", str(port),
                         "--https-port", str(port + 101), "--proxy-port", str(port + 11),
                         "--state-dir", str(tmp_path / "s"))
    try:
        assert code == 0, out
        script = ("import urllib.request,sys\n"
                  "for u in sys.argv[1:]: print(urllib.request.urlopen(u).read().decode())")
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        res = subprocess.run([sys.executable, "-m", "mockyard.serve", "exec", "--url",
                              out["url"], "--", sys.executable, "-c", script,
                              "https://api.real.test/ping", "http://api.real.test/ping"],
                             env=env, capture_output=True, text=True, timeout=60)
        assert res.stdout.count('"pong": 1') == 2, res.stderr
        calls = httpx.get(f"{out['url']}/__mocks/calls").json()["calls"]
        assert [(c["scheme"], c.get("via_proxy")) for c in calls] == [("https", True),
                                                                      ("http", True)]
    finally:
        assert main(["stop", "--port", str(port)]) == 0
