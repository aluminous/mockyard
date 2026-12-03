"""`mockyard calls` against `serve all`: unknown services, honest empty results, `--expect`,
`--wait`, and `mockyard mark` + `--since` across a restart of serve (an agent checks side
effects from a shell with these)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard.cli import main

from .conftest import Proc, make_workspace, spawn, wait_healthy


def _serve(ws: dict[str, Path], workdir: Path) -> Proc:
    proc = spawn("all", ["all", "--config", str(ws["config"]), "--state", str(ws["state"]),
                         "--mocks", str(ws["mocks"]), "--data", str(ws["data"]),
                         "--port-base", "0"], workdir)
    wait_healthy(proc.wait_started()["control"])
    return proc


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Proc]:
    root = tmp_path_factory.mktemp("calls")
    proc = _serve(make_workspace(root), root)
    try:
        yield proc
    finally:
        proc.terminate()


@pytest.fixture
def ctl(served: Proc) -> list[str]:
    httpx.post(served.url() + "/__admin/reset", timeout=30).raise_for_status()
    return ["--control", served.url()]


def _post(proc: Proc, path: str = "/v1/items", delay: float = 0.0) -> None:
    time.sleep(delay)
    httpx.post(proc.url("mocks") + "/_/items" + path, json={}, timeout=10)


def _later(proc: Proc, path: str, delay: float) -> threading.Thread:
    thread = threading.Thread(target=_post, args=(proc, path, delay))
    thread.start()
    return thread


def test_unknown_service_is_bad_input(served: Proc, ctl: list[str], capsys: Any) -> None:
    assert main(["calls", "itemz", *ctl]) == 2
    err = capsys.readouterr().err
    assert "unknown mock 'itemz'; known: ['items']" in err and "ghes and spinnaker" in err
    assert main(["calls", "ghes", "--since", "1", *ctl]) == 2
    assert "holds the calls of mocks only" in capsys.readouterr().err


def test_empty_result_says_what_was_asked(served: Proc, ctl: list[str], capsys: Any) -> None:
    assert main(["calls", "items", *ctl]) == 0
    assert "no calls recorded on items" in capsys.readouterr().out
    _post(served)
    assert main(["calls", "items", "--method", "GET", "--path", "/v1/*", *ctl]) == 0
    out = capsys.readouterr().out
    assert out.strip() == "no calls on items match --method GET --path /v1/*"


def test_expect_and_expect_none(served: Proc, ctl: list[str], capsys: Any) -> None:
    _post(served)
    assert main(["calls", "items", "--expect", "1", *ctl]) == 0
    assert "POST /v1/items -> 201" in capsys.readouterr().out
    assert main(["calls", "items", "--expect", "2", *ctl]) == 1
    out = capsys.readouterr().out
    assert "POST /v1/items -> 201" in out and out.rstrip().endswith("expected 2, got 1")
    assert main(["calls", "items", "--expect-none", "--path", "/v1/other", *ctl]) == 0
    assert main(["calls", "items", "--expect-none", *ctl]) == 1
    assert "expected 0, got 1" in capsys.readouterr().out
    assert main(["calls", "items", "--expect", "1", "--json", *ctl]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_wait_returns_early_or_fails_at_the_timeout(served: Proc, ctl: list[str],
                                                    capsys: Any) -> None:
    thread = _later(served, "/v1/late", 0.5)
    started = time.monotonic()
    assert main(["calls", "items", "--path", "/v1/late", "--wait", "20", "--expect", "1",
                 *ctl]) == 0
    assert time.monotonic() - started < 5
    thread.join()
    started = time.monotonic()
    assert main(["calls", "items", "--path", "/v1/never", "--wait", "0.6", *ctl]) == 1
    assert 0.6 <= time.monotonic() - started < 5
    assert "(waited 0.6 s)" in capsys.readouterr().out
    # --expect-none --wait: watch, and fail as soon as one appears
    thread = _later(served, "/v1/oops", 0.5)
    started = time.monotonic()
    assert main(["calls", "items", "--path", "/v1/oops", "--wait", "20", "--expect-none",
                 *ctl]) == 1
    assert time.monotonic() - started < 5
    thread.join()
    assert main(["calls", "items", "--path", "/v1/quiet", "--wait", "0.3", "--expect-none",
                 *ctl]) == 0


def test_mark_and_since_across_a_restart_of_serve(tmp_path: Path, capsys: Any) -> None:
    ws = make_workspace(tmp_path)
    proc = _serve(ws, tmp_path)
    try:
        ctl = ["--control", proc.url()]
        assert main(["mark", *ctl]) == 0
        before = int(capsys.readouterr().out)
        for _ in range(3):
            _post(proc, "/v1/before")
        assert main(["mark", *ctl]) == 0
        between = int(capsys.readouterr().out)
        assert between > before
        assert proc.terminate() == 0
        proc = _serve(ws, tmp_path)
        ctl = ["--control", proc.url()]
        _post(proc, "/v1/after")
        assert main(["calls", "items", "--since", str(before), "--expect", "4", *ctl]) == 0
        capsys.readouterr()
        assert main(["calls", "items", "--since", str(between), "--expect", "1", "--json",
                     *ctl]) == 0
        [call] = json.loads(capsys.readouterr().out)
        assert call["request"]["path"] == "/v1/after" and call["n"] == 1
        assert main(["calls", "items", "--since", str(between), "--method", "GET", *ctl]) == 0
        assert capsys.readouterr().out.strip() == \
            f"no calls on items match --method GET --since {between}"
        # --since --wait: the journal long-poll returns once the call is journalled
        thread = _later(proc, "/v1/late", 0.5)
        started = time.monotonic()
        assert main(["calls", "items", "--since", str(between), "--path", "/v1/late",
                     "--wait", "20", "--expect", "1", *ctl]) == 0
        assert time.monotonic() - started < 5
        thread.join()
        # the per-service cursor from before the restart is stale: warned about
        assert main(["calls", "items", "--after", "3", *ctl]) == 0
        assert "--after 3 is above the newest call's seq (2)" in capsys.readouterr().err
        assert main(["mark", "--json", *ctl]) == 0
        assert json.loads(capsys.readouterr().out)["mark"] > between
    finally:
        proc.terminate()


def test_unknown_service_when_no_mocks_run(monkeypatch: pytest.MonkeyPatch,
                                           capsys: Any) -> None:
    from mockyard.testing.backend import Endpoints

    monkeypatch.setattr("mockyard.testing.backend.endpoints_from_control", lambda control:
                        Endpoints(control=control, components={"ghes": "http://127.0.0.1:9"}))
    assert main(["calls", "pagr", "--control", "http://127.0.0.1:9"]) == 2
    assert "unknown service 'pagr'; running: ghes (no mocks)" in capsys.readouterr().err
