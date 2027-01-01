"""`mockyard calls|fault <service>` find an environment's emulators (`-f`), as other commands
do (pipelib: `cannot reach mockyard control at http://127.0.0.1:7300`, no `-f`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fakes import EXAMPLES, FakeRunner
from starlette.applications import Starlette

from mockyard.cli import faults as cli_faults
from mockyard.cli import main
from mockyard.cluster import Environment
from mockyard_emulators.core.app import BackgroundServer
from mockyard_emulators.core.service import ServiceLayer


def _ghes_like() -> Any:
    inner, layer = Starlette(), ServiceLayer("ghes", "/__ghes")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        await layer(scope, receive, send, inner)

    return app


def test_calls_with_f_goes_through_a_forward_to_the_environment(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    opened: list[tuple[str, str, list[int]]] = []
    stopped: list[bool] = []
    srv = BackgroundServer(_ghes_like())

    class FakeForward:
        def __init__(self, kubeconfig: Path, ns: str, target: str, ports: list[int],
                     **kw: Any) -> None:
            opened.append((ns, target, ports))

        def start(self, timeout: float = 0) -> None:
            pass

        def url(self, port: int) -> str:
            return srv.url

        def stop(self) -> None:
            stopped.append(True)

    real_load = Environment.load
    monkeypatch.setattr("mockyard.core.portforward.PortForward", FakeForward)
    monkeypatch.setattr(Environment, "load", lambda path, workspace=None: real_load(
        EXAMPLES / "hub-emulators.yaml", workspace=tmp_path, runner=FakeRunner()))
    monkeypatch.delenv("MOCKYARD_CONTROL_URL", raising=False)
    with srv:
        assert main(["calls", "ghes", "-f", str(tmp_path / "mockyard.yaml")]) == 0
    assert "no calls recorded on ghes" in capsys.readouterr().out
    assert opened == [("mockyard-system", "deployment/emulators", [7301])]
    assert stopped == [True]


def test_no_control_and_no_topology_says_how(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             capsys: Any) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MOCKYARD_CONTROL_URL", raising=False)
    monkeypatch.setattr(cli_faults, "DEFAULT_CONTROL", "http://127.0.0.1:9")
    assert main(["calls", "ghes"]) == 1
    err = capsys.readouterr().err
    assert "cannot reach mockyard control" in err and "pass -f <topology>" in err
