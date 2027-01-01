"""``mockyard ghes serve`` and ``mockyard spinnaker serve``: ``serve all`` for one emulator
(without HTTPS and the proxy: packages/emulators/tests/ghes/test_cli.py)."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mockyard.cli import main
from mockyard.serve import supervisor

from .test_tls import https


@pytest.fixture(autouse=True)
def _restore_no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_PROXY", "no_proxy"):  # the command adds this machine to them
        monkeypatch.setenv(name, "")


def serve(monkeypatch: pytest.MonkeyPatch, check: Any, *argv: str) -> int:
    """Run the command in this process; once it listens, ``check(endpoints)`` in a thread,
    then stop it."""
    import asyncio

    run_all = supervisor.run_all

    async def checked(opts: Any, *, ready: Any) -> None:
        stop = asyncio.Event()
        failed: list[BaseException] = []

        async def look(endpoints: dict[str, Any]) -> None:
            try:
                await asyncio.to_thread(check, endpoints)
            except BaseException as exc:  # noqa: BLE001 - raised again below
                failed.append(exc)
            finally:
                stop.set()

        tasks = []

        def listening(endpoints: dict[str, Any], components: dict[str, Any]) -> None:
            ready(endpoints, components)
            tasks.append(asyncio.create_task(look(endpoints)))

        await run_all(opts, stop=stop, ready=listening)
        if failed:
            raise failed[0]

    monkeypatch.setattr("mockyard.serve.cli.run_all", checked)
    return main([*argv, "--port", "0"])


def test_spinnaker_serve_without_a_config(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def check(ep: dict[str, Any]) -> None:
        # Gate's paths match no prefix: they go to the only component, whatever the Host.
        for headers in ({}, {"Host": "gate.corp.test"}):
            r = httpx.get(f"{ep['control']}/applications", headers=headers)
            assert r.status_code == 200 and r.json() == []
        health = httpx.get(f"{ep['control']}/__spinnaker/healthz").json()["spinnaker"]
        assert health["scale"] == 0.1
        assert httpx.get(f"{ep['control']}/__admin/healthz").json()["ok"] is True
        port = int(ep["https"]["spinnaker"].rsplit(":", 1)[1])
        assert https(port, "gate", "/applications", Path(ep["ca"]))[0] == 200

    data = tmp_path / "data"
    assert serve(monkeypatch, check, "spinnaker", "serve", "--data", str(data),
                 "--scale", "0.1") == 0
    assert "Spinnaker emulator on http://127.0.0.1:" in capsys.readouterr().err
    assert [p.name for p in data.iterdir()] == ["ca"]  # the journal stayed in memory


def test_ghes_serve_applies_a_config_change(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config"
    config.mkdir()  # empty: an instance with nothing in it, as before

    def check(ep: dict[str, Any]) -> None:
        url = f"{ep['control']}/api/v3/users/zoe"
        assert httpx.get(url).status_code == 404
        (config / "ghes.yaml").write_text(yaml.safe_dump({"users": [{"login": "zoe"}]}))
        httpx.post(f"{ep['control']}/__admin/reconcile").raise_for_status()
        assert httpx.get(url).json()["login"] == "zoe"
        assert Path(ep["ca"]).is_relative_to(tmp_path / "data")
        port = int(ep["https"]["ghes"].rsplit(":", 1)[1])
        assert https(port, "ghes", "/api/v3/meta", Path(ep["ca"]))[0] == 200

    assert serve(monkeypatch, check, "ghes", "serve", "--config", str(config),
                 "--data", str(tmp_path / "data")) == 0


def test_a_failed_start_is_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "spinnaker").mkdir()
    (tmp_path / "spinnaker" / "auth.yaml").write_text("x509: {port: 8085}\n")
    data = ["--data", str(tmp_path / "data")]
    assert main(["spinnaker", "serve", "--config", str(tmp_path), "--port", "0", *data]) == 2
    err = capsys.readouterr().err
    assert "error: x509: " in err and "ca.pem is missing" in err and "Traceback" not in err
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = str(taken.getsockname()[1])
        assert main(["ghes", "serve", "--config", str(tmp_path), "--port", port, *data]) == 2
    assert f"cannot listen on 127.0.0.1:{port}" in capsys.readouterr().err
