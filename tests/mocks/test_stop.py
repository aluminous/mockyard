"""Stopping a `mock run` host without `kill` (`mock stop`, `POST /__mocks/shutdown`), and a
recording host picking up `capture --write --drop-proxy` without a restart (`--reload`)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from mockyard.mocks import MockHost
from mockyard.mocks.cli import main

from .conftest import write_mock
from .test_cli import start_run, stop


def run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def wait_exit(server, timeout: float = 15) -> tuple[int, str]:
    code = server.proc.wait(timeout)
    return code, server.proc.stdout.read() if server.proc.stdout else ""


def test_mock_stop_ends_mock_run_cleanly(tmp_path: Path, capsys) -> None:
    write_mock(tmp_path / "mocks", "real", stubs=[{"method": "GET", "path": "/ping",
                                                   "response": {"json": {"pong": True}}}])
    server = start_run(tmp_path / "mocks", tmp_path / "state")
    try:
        assert httpx.get(server.url + "/_/real/ping").json() == {"pong": True}
        port = server.url.rsplit(":", 1)[1]
        code, out = run_json(capsys, "stop", "--port", port)
        assert code == 0 and out == {"ok": True, "url": server.url, "stopped": True}
        rc, output = wait_exit(server)
        assert rc == 0, output
        assert f"stop it: mockyard mock stop --port {port}" in output
        journal = (tmp_path / "state" / "journal.jsonl").read_text()
        assert '"mocks.call"' in journal  # flushed before the process ended
        code, out = run_json(capsys, "stop", "--port", port)  # nothing left to stop
        assert code == 3 and "already stopped" in out["error"]
    finally:
        if server.proc.poll() is None:
            stop(server)


def test_shutdown_is_refused_where_mock_run_did_not_start_the_host(tmp_path: Path) -> None:
    write_mock(tmp_path / "mocks", "real")
    host = MockHost(tmp_path / "mocks")  # as the in-cluster mocks container builds it
    with TestClient(host) as client:
        r = client.post("/__mocks/shutdown")
        assert r.status_code == 409 and "mockyard mock run" in r.json()["error"]
        called = []
        host.shutdown_hook = lambda: called.append(True)
        assert client.post("/__mocks/shutdown").json() == {"ok": True, "stopping": True}
        assert called == [True]
    host.close()


def test_drop_proxy_takes_effect_in_a_reloading_host(tmp_path: Path, capsys,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # `calls` merges ./.mockyard/mocks-local when it exists
    write_mock(tmp_path / "upstream", "real", stubs=[
        {"method": "GET", "path": "/v1/items/1", "response": {"json": {"id": "1"}}},
        {"method": "GET", "path": "/v1/items/2", "response": {"json": {"id": "2"}}}])
    upstream = start_run(tmp_path / "upstream", tmp_path / "upstream-state")
    mocks = tmp_path / "mocks"
    try:
        assert main(["new", "billing", "--dir", str(mocks), "--proxy",
                     upstream.url + "/_/real"]) == 0
        host = start_run(mocks, tmp_path / "state", "--reload", "--poll", "0.1")
        try:
            assert httpx.get(host.url + "/_/billing/v1/items/1").json() == {"id": "1"}
            code, out = run_json(capsys, "capture", "billing", "--dir", str(mocks), "--url",
                                 host.url, "--write", "--drop-proxy")
            assert code == 0 and out["write"]["proxy_removed"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:  # the poll reloads the edited folder
                info = httpx.get(host.url + "/__mocks/mocks/billing").json()
                if not info.get("proxy"):
                    break
                time.sleep(0.1)
            # recorded: answered by the new stub; not recorded: no longer forwarded
            assert httpx.get(host.url + "/_/billing/v1/items/1").json() == {"id": "1"}
            r = httpx.get(host.url + "/_/billing/v1/items/2")
            assert r.status_code == 501, r.text
            code, out = run_json(capsys, "calls", "billing", "--url", host.url)
            assert [c["matched_by"] for c in out["calls"]][-2:] == ["stub", "none"]
            assert run_json(capsys, "stop", "--url", host.url)[0] == 0
            assert wait_exit(host)[0] == 0
        finally:
            if host.proc.poll() is None:
                stop(host)
    finally:
        stop(upstream)
