"""The shared service capabilities (``mockyard.runtime.service``): fault rules, effects, the
call journal and admin endpoints, in-process and over a real socket."""

from __future__ import annotations

import random
import time
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from mockyard.runtime.app import BackgroundServer
from mockyard.runtime.service import (
    FaultError,
    FaultsClient,
    FaultSet,
    InjectedFault,
    ServiceLayer,
    parse_fault,
    path_matches,
)


def make_app() -> tuple[Any, dict[str, Any]]:
    """A toy emulator: ``POST /work`` counts the work it did; ``/__toy/x`` is admin."""
    seen: dict[str, Any] = {"work": 0, "at": []}

    async def work(request: Request) -> JSONResponse:
        seen["work"] += 1
        seen["at"].append(time.perf_counter())
        return JSONResponse({"done": seen["work"], "body": await request.json()}, 201)

    async def admin(request: Request) -> JSONResponse:
        return JSONResponse({"admin": True})

    inner = Starlette(routes=[Route("/work", work, methods=["POST"]),
                              Route("/big", lambda r: JSONResponse({"x": "y" * 5000})),
                              Route("/__toy/x", admin)])
    layer = ServiceLayer("toy", "/__toy")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        await layer(scope, receive, send, inner)

    app.layer = layer  # type: ignore[attr-defined]
    return app, seen


def test_path_patterns() -> None:
    assert path_matches("/pipelines/{app}/{name}", "/pipelines/shop/deploy")
    assert not path_matches("/pipelines/{app}", "/pipelines/shop/deploy")
    assert path_matches("/api/v3/repos/**", "/api/v3/repos/acme/app/pulls/1")
    assert path_matches("/api/v3/repos/*/app", "/api/v3/repos/acme/app/")
    assert path_matches("/a/b c", "/a/b%20c")
    assert not path_matches("/api/v3/repos/*", "/api/v3/repos/acme/app")


def test_parse_rejects_contradictions() -> None:
    ok = parse_fault({"status": 503}, service="s", fault_id="f1")
    assert ok.effect == "status" and ok.to_dict()["service"] == "s"
    for raw, words in [
        ({"status": 503, "drop": True}, "exclude each other"),
        ({"reset": True, "delay_after_ms": 5}, "before handling"),
        ({"handled": True}, "needs a status"),
        ({"method": "GET"}, "at least one effect"),
        ({"preset": "nope"}, "not known"),
        ({"times": 0, "status": 500}, "positive integer"),
        ({"probability": 2, "status": 500}, r"\(0, 1\]"),
        ({"bogus": 1}, "unknown key"),
        ({"body": "x"}, "needs a status"),
    ]:
        with pytest.raises(FaultError, match=words):
            parse_fault(raw, service="s", fault_id="f", presets={})
    assert parse_fault({"preset": "slow"}, service="s", fault_id="f",
                       presets={"slow": 429}).status == 429


def test_fault_set_newest_wins_counts_and_probability() -> None:
    faults = FaultSet(rng=random.Random(7))
    faults.add({"status": 500}, service="s")
    faults.add({"status": 503, "path": "/x", "times": 2}, service="s")
    faults.add({"status": 401, "header": {"authorization": "token bad*"}}, service="s")
    pick = faults.pick
    assert pick("s", "GET", "/x", {"authorization": "token badone"}).status == 401
    assert pick("s", "GET", "/x", {}).status == 503
    assert pick("s", "GET", "/x", {}).status == 503
    assert pick("s", "GET", "/x", {}).status == 500  # the count-limited one is used up
    assert pick("other", "GET", "/x", {}) is None
    [limited] = [f for f in faults.list() if f.times]
    assert limited.hits == 2 and limited.exhausted
    # same matcher replaces
    faults.add({"status": 502}, service="s")
    assert [f.status for f in faults.list() if f.path is None and not f.header] == [502]
    flaky = FaultSet(rng=random.Random(1))
    flaky.add({"status": 503, "probability": 0.5}, service="s")
    hits = sum(1 for _ in range(200) if flaky.pick("s", "GET", "/", {}))
    assert 60 < hits < 140


def test_layer_records_calls_and_applies_status_in_process() -> None:
    app, seen = make_app()
    with TestClient(app) as client:
        faults = FaultsClient(client, "/__toy")
        assert client.get("/__toy/x").json() == {"admin": True}  # admin passes, unrecorded
        fault = faults.fault(status=503, path="/work", times=1)
        assert isinstance(fault, InjectedFault) and fault["effect"] == "status"
        r = client.post("/work", json={"n": 1}, headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 503 and r.json()["error"] == "mockyard: injected fault"
        assert seen["work"] == 0  # not handled
        assert client.post("/work", json={"n": 2}).status_code == 201
        assert fault.refresh().hits == 1
        calls = faults.calls()
        assert [c["response"]["status"] for c in calls] == [503, 201]
        first, second = calls
        assert first["matched_by"] == "fault" and first["fault"]["id"] == fault.id
        assert first["request"]["headers"]["authorization"] == "Bearer <redacted>"
        assert first["request"]["body"] == {"n": 1}
        assert second["response"]["body"] == {"done": 1, "body": {"n": 2}}
        assert faults.calls(status=201) == [second]
        assert faults.calls(path="/w*") == calls
        assert faults.calls(after=first["seq"]) == [second]
        # handled, then the status: the work is done, the client sees an error
        faults.fault(status=504, handled=True, body={"message": "upstream timed out"},
                     headers={"x-lb": "edge"})
        r = client.post("/work", json={})
        assert seen["work"] == 2 and r.status_code == 504
        assert r.json() == {"message": "upstream timed out"} and r.headers["x-lb"] == "edge"
        with pytest.raises(ValueError, match="exclude"):
            faults.fault(status=500, reset=True)
        app.layer.reset()  # type: ignore[attr-defined]
        assert faults.faults() == [] and faults.calls() == []


def test_drop_and_reset_in_process_raise_what_httpx_raises() -> None:
    app, seen = make_app()
    with TestClient(app) as client:
        faults = FaultsClient(client, "/__toy")
        with faults.fault(drop=True, path="/work"):
            with pytest.raises(httpx.RemoteProtocolError):
                client.post("/work", json={})
            assert seen["work"] == 1  # handled before the drop
        assert faults.faults() == []  # the context manager cleared it
        faults.fault(reset=True)
        with pytest.raises(httpx.ReadError):
            client.post("/work", json={})
        assert seen["work"] == 1
        [dropped, reset] = faults.calls()
        assert dropped["error"].startswith("handled") and dropped["response"]["status"] == 0
        assert reset["error"].startswith("connection reset")


def test_effects_over_a_real_socket() -> None:
    """Under uvicorn the connection really closes: drop -> no response, reset -> RST; delays
    before and after handling; a slow body."""
    app, seen = make_app()
    with BackgroundServer(app) as srv, httpx.Client(base_url=srv.url, timeout=5) as http:
        faults = FaultsClient(http, "/__toy")
        drop = faults.fault(drop=True, path="/work", times=1)
        with pytest.raises(httpx.RemoteProtocolError):
            http.post("/work", json={})
        assert seen["work"] == 1
        assert http.post("/work", json={}).status_code == 201  # times=1: used up
        drop.clear()
        faults.fault(reset=True, times=1)
        with pytest.raises((httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError)):
            http.post("/work", json={})
        assert seen["work"] == 2
        # delay after handling: the work happens at once, the answer comes late
        faults.fault(delay_after_ms=300, path="/work")
        started = time.perf_counter()
        with pytest.raises(httpx.ReadTimeout):
            http.post("/work", json={}, timeout=0.15)
        assert seen["work"] == 3 and seen["at"][-1] - started < 0.15
        time.sleep(0.3)
        faults.clear_faults()
        # delay before handling: nothing done until the delay passed
        faults.fault(delay_ms=300, path="/work")
        started = time.perf_counter()
        with pytest.raises(httpx.ReadTimeout):
            http.post("/work", json={}, timeout=0.15)
        assert seen["work"] == 3
        time.sleep(0.35)
        assert seen["work"] == 4 and seen["at"][-1] - started >= 0.3
        faults.clear_faults()
        faults.fault(slow_body_ms=300, path="/big")
        started = time.perf_counter()
        r = http.get("/big")
        assert r.status_code == 200 and len(r.json()["x"]) == 5000
        assert time.perf_counter() - started >= 0.25
        # the server still serves normally afterwards
        faults.clear_faults()
        assert http.post("/work", json={}).status_code == 201


def test_a_client_that_gives_up_does_not_stop_the_handling() -> None:
    """shipwatch bug 1: a request already received is handled even if the client goes away
    during ``delay_ms`` (the handler sees the body, not the disconnect, as in the mock host
    and in a real server); the record has the handler's answer and says it was not received,
    never a 500 nobody sent. The same for the other effects on a real socket."""
    app, seen = make_app()
    layer = app.layer  # type: ignore[attr-defined]
    with BackgroundServer(app) as srv, httpx.Client(base_url=srv.url, timeout=5) as http:
        faults = FaultsClient(http, "/__toy")

        def last() -> dict[str, Any]:
            return [c for c in layer.calls if c["request"]["path"] != "/__toy/faults"][-1]

        def gave_up(timeout: float, path: str = "/work", **kw: Any) -> None:
            with httpx.Client(base_url=srv.url) as c, pytest.raises(httpx.ReadTimeout):
                c.request(kw.pop("method", "POST"), path, json={"n": 1}, timeout=timeout)

        for effect in ({"delay_ms": 300}, {"delay_after_ms": 300}):
            fault = faults.fault(path="/work", times=1, **effect)
            before = seen["work"]
            gave_up(0.1)
            time.sleep(0.45)
            assert seen["work"] == before + 1, effect
            call = last()
            assert call["response"]["status"] == 201, (effect, call)
            assert call["response"]["body"]["body"] == {"n": 1}
            assert "answer not received" in call["error"]
            fault.clear()
        faults.fault(slow_body_ms=600, path="/big", times=1)
        gave_up(0.02, "/big", method="GET")  # chunks come about 67 ms apart
        time.sleep(0.7)
        assert last()["response"]["status"] == 200 and "not received" in last()["error"]
        for effect, error in (({"drop": True}, "handled"), ({"reset": True}, "connection")):
            fault = faults.fault(path="/work", times=1, **effect)
            with pytest.raises(httpx.TransportError):
                http.post("/work", json={})
            assert last()["error"].startswith(error), effect
            assert last()["response"]["status"] == 0
            fault.clear()
        # an answer that did arrive has no note
        assert http.post("/work", json={}).status_code == 201
        assert "error" not in last()


def test_cli_adds_lists_and_clears_faults_and_shows_calls(capsys: Any) -> None:
    from mockyard.cli import main

    app, _ = make_app()
    app.layer.service = "spinnaker"  # type: ignore[attr-defined]
    app.layer.admin_prefix = "/__spinnaker"  # type: ignore[attr-defined]
    with BackgroundServer(app) as srv:
        url = ["--url", srv.url]
        assert main(["fault", "add", "gate", *url, "--status", "503", "--path", "/work",
                     "--times", "2"]) == 0
        assert "spinnaker  * /work  status  status=503 times=2  hits=0" in \
            capsys.readouterr().out
        assert httpx.post(srv.url + "/work", json={}).status_code == 503
        assert main(["fault", "list", "spinnaker", *url, "--json"]) == 0
        [listed] = __import__("json").loads(capsys.readouterr().out)
        assert listed["hits"] == 1 and "spent" not in listed
        assert httpx.post(srv.url + "/work", json={}).status_code == 503
        assert main(["fault", "list", "spinnaker", *url]) == 0  # promoter N8: times used up
        assert "hits=2  SPENT (no longer applies)" in capsys.readouterr().out
        assert main(["calls", "spinnaker", *url]) == 0
        out = capsys.readouterr().out
        assert "POST /work -> 503" in out and f"fault {listed['id']} status" in out
        assert main(["fault", "clear", "spinnaker", *url, listed["id"]]) == 0
        assert main(["fault", "list", "spinnaker", *url]) == 0
        assert "no faults on spinnaker" in capsys.readouterr().out
        assert main(["fault", "add", "spinnaker", *url, "--drop", "--status", "500"]) == 1
        assert "exclude each other" in capsys.readouterr().err
