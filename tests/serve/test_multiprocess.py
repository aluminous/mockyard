"""``mockyard serve control|ghes|mocks`` as separate processes, control started last."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mockyard_emulators.core.app import BackgroundServer
from mockyard_emulators.core.projector import read_watermark
from mockyard_emulators.ghes.client import GhesAdmin

from .conftest import Proc, free_port, make_workspace, spawn, wait_healthy

pytestmark = pytest.mark.timeout(90)


class Stack:
    def __init__(self, ws: dict[str, Path], procs: dict[str, Proc], control: str) -> None:
        self.ws = ws
        self.procs = procs
        self.control = control
        self.seed_refs: dict[str, dict[str, str]] = {}

    def url(self, name: str) -> str:
        return self.procs[name].url(name)

    def events(self, after: int = 0) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while True:
            page = httpx.get(f"{self.control}/__admin/events",
                             params={"after": after, "limit": 5000}).json()
            out += page["events"]
            if not page["events"] or page["events"][-1]["seq"] >= page["last_seq"]:
                return out
            after = page["events"][-1]["seq"]

    def reset(self, **body: Any) -> httpx.Response:
        return httpx.post(f"{self.control}/__admin/reset", json=body or None, timeout=60)


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    root = tmp_path_factory.mktemp("multi")
    ws = make_workspace(root)
    port = free_port()
    control = f"http://127.0.0.1:{port}"
    procs: dict[str, Proc] = {}
    try:
        procs["ghes"] = spawn("ghes", ["ghes", "--config", str(ws["config"]), "--data",
                                       str(ws["data"] / "ghes"), "--control", control,
                                       "--port", "0"], root)
        procs["mocks"] = spawn("mocks", ["mocks", "--dir", str(ws["mocks"]), "--control",
                                         control, "--port", "0", "--reload-interval", "0.2"],
                               root)
        for proc in procs.values():
            proc.wait_started()
        s = Stack(ws, procs, control)
        # traffic while control is still down: buffered in the components' sinks
        mocks = s.url("mocks")
        for n in range(1, 6):
            r = httpx.post(f"{mocks}/_/items/v1/items", json={"n": n})
            assert r.status_code == 201
        assert httpx.get(f"{s.url('ghes')}/api/v3/meta").status_code == 200
        health = httpx.get(f"{mocks}/healthz").json()
        assert health["ok"] is False and health["sink"]["queued"] > 0  # backlog, honestly
        procs["control"] = spawn("control", [
            "control", "--state", str(ws["state"]), "--config", str(ws["config"]),
            "--journal", str(ws["data"] / "journal.jsonl"), "--port", str(port),
            "--expect", "ghes,mocks"], root)
        procs["control"].wait_started()
        wait_healthy(control)
        s.seed_refs = {r["full_name"]: r["refs"] for r in GhesAdmin(s.url("ghes")).repos()}
        yield s
    finally:
        for proc in procs.values():
            proc.kill()


def test_every_entrypoint_reports_healthy(stack: Stack) -> None:
    health = wait_healthy(stack.control)
    assert set(health["components"]) == {"ghes", "mocks"} and health["missing"] == []
    for name in ("ghes", "mocks"):
        own = httpx.get(stack.url(name) + "/healthz").json()
        assert own["ok"] and own["component"] == name
        assert own["sink"]["sink"] == "http" and own["sink"]["dropped"] == 0
        assert health["components"][name]["sink"]["sent"] > 0
    info = httpx.get(stack.control + "/__admin/info").json()
    assert {c["name"]: c["url"] for c in info["components"]} == {
        "ghes": stack.url("ghes"), "mocks": stack.url("mocks")}
    lines = stack.procs["control"].log_lines()
    assert lines and all({"ts", "level", "process", "msg"} <= set(line) for line in lines)
    assert any(line["msg"] == "component registered" for line in lines)


def test_events_before_control_arrive_complete_and_in_order(stack: Stack) -> None:
    events = stack.events()
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    calls = [e for e in events if e["kind"] == "mocks.call"][:5]
    assert [e["data"]["id"] for e in calls] == [f"items-{n}" for n in range(1, 6)]
    assert [e["state"]["request"]["body"] for e in calls] == [{"n": n} for n in range(1, 6)]
    ghes = [e["kind"] for e in events if e["source"] == "ghes"]
    assert ghes.index("ghes.reset") < ghes.index("ghes.repo.baseline")
    assert "ghes.api.request" in ghes


def test_reset_orchestration(stack: Stack) -> None:
    gh = GhesAdmin(stack.url("ghes"))
    before = stack.reset().json()
    gh.create_repo("acme", "scratch", files={"a.txt": "1\n"})
    gh.commit_files("acme", "app", {"README.md": "changed\n"}, branch="main")
    mocks = stack.url("mocks")
    assert httpx.post(f"{mocks}/__mocks/expectations",
                      json={"mock": "items", "path": "/x"}).status_code == 201
    assert httpx.post(f"{mocks}/_/items/v1/items", json={}).status_code == 201

    resp = stack.reset()
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["epoch"] == before["epoch"] + 1
    assert set(result["components"]) == {"ghes", "mocks"}
    assert list(result["timings_ms"]) == ["reset", "quiesce", "epoch", "baseline", "settle",
                                          "projected"]
    # GHES back to its seed, mocks cleared
    assert {r["full_name"]: r["refs"] for r in gh.repos()} == stack.seed_refs
    assert httpx.get(f"{mocks}/__mocks/expectations").json()["expectations"] == []
    assert httpx.get(f"{mocks}/__mocks/calls").json()["calls"] == []
    # the new epoch's tree is complete on its own, the previous one is under history/
    state = stack.ws["state"]
    assert read_watermark(state) >= result["seq"]
    for entity in ("ghes/repos/acme/app", "ghes/repos/alice/notes", "config-status/ghes",
                   "mocks/items/status"):
        doc = yaml.safe_load((state / f"{entity}.yaml").read_text())
        assert doc["meta"]["epoch"] == result["epoch"], entity
    assert not (state / "ghes/repos/acme/scratch.yaml").exists()
    old = state / "history" / f"epoch-{before['epoch']}"
    assert (old / "ghes/repos/acme/scratch.yaml").is_file()
    assert (old / "mocks/items/calls").is_dir()
    app = yaml.safe_load((state / "ghes/repos/acme/app.yaml").read_text())
    assert app["refs"] == stack.seed_refs["acme/app"]
    # every event of the new epoch: the bump, then baselines only
    new = [e for e in stack.events() if e["epoch"] == result["epoch"]]
    assert new[0]["kind"] == "control.epoch.bumped" and new[0]["seq"] == result["bump_seq"]
    assert {e["kind"] for e in new[1:]} <= {"ghes.config.baseline", "ghes.repo.baseline",
                                            "mocks.status"}
    # serialized: concurrent resets run one after the other
    async def two() -> list[int]:
        async with httpx.AsyncClient(timeout=60) as http:
            rs = await asyncio.gather(*(http.post(f"{stack.control}/__admin/reset")
                                        for _ in range(2)))
        return sorted(r.json()["epoch"] for r in rs)

    assert asyncio.run(two()) == [result["epoch"] + 1, result["epoch"] + 2]


def test_test_id_reaches_mock_records(stack: Stack) -> None:
    r = httpx.put(f"{stack.control}/__admin/test", json={"test": "suite::case"})
    assert r.status_code == 200
    mocks = stack.url("mocks")
    httpx.post(f"{mocks}/_/items/v1/items", json={})
    [call] = httpx.get(f"{mocks}/__mocks/calls").json()["calls"][-1:]
    assert call["test"] == "suite::case"
    httpx.post(f"{stack.control}/__admin/flush")
    last = stack.events()[-1]
    assert last["test"] == "suite::case" and last["state"]["test"] == "suite::case"
    httpx.put(f"{stack.control}/__admin/test", json={"test": None})


def test_failing_component_reset_is_reported(stack: Stack) -> None:
    async def broken(request: Request) -> JSONResponse:
        return JSONResponse({"error": "disk on fire"}, status_code=500)

    async def slow(request: Request) -> JSONResponse:
        await asyncio.sleep(1)
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/__component/broken/reset", broken, methods=["POST"]),
                            Route("/__component/slow/reset", slow, methods=["POST"])])
    epoch = httpx.get(stack.control + "/__admin/info").json()["epoch"]
    with BackgroundServer(app) as fake:
        for name in ("broken", "slow"):
            r = httpx.post(stack.control + "/__admin/components",
                           json={"name": name, "url": fake.url, "version": "test"})
            assert r.status_code == 200
        try:
            resp = stack.reset(timeout=0.3)
            assert resp.status_code == 502
            body = resp.json()
            assert body["phase"] == "reset" and set(body["failed"]) == {"broken", "slow"}
            assert "disk on fire" in body["failed"]["broken"]
            assert "timed out after 0.3s" in body["failed"]["slow"]
            assert "broken" in body["error"] and "slow" in body["error"]
            assert body["epoch"] == epoch  # no bump after a failed reset
            assert httpx.get(stack.control + "/__admin/healthz").json()["ok"] is False
        finally:
            for name in ("broken", "slow"):
                httpx.delete(f"{stack.control}/__admin/components/{name}")
    assert stack.reset().status_code == 200


def test_config_change_is_polled_and_reported_per_component(stack: Stack) -> None:
    config = stack.ws["config"]
    original = (config / "ghes.yaml").read_text()
    data = yaml.safe_load(original)
    data["repositories"].append({"owner": "acme", "name": "added-by-config"})
    try:
        (config / "ghes.yaml").write_text(yaml.safe_dump(data))
        (config / ".generation").write_text("gen-2\n")  # what `mockyard` bumps on sync

        def status() -> dict[str, Any] | None:
            r = httpx.get(f"{stack.control}/__admin/entities/config-status/ghes")
            return r.json()["state"] if r.status_code == 200 else None

        end = time.monotonic() + 10
        while (s := status()) is None or s["generation"] != "gen-2":
            assert time.monotonic() < end, f"config not picked up: {s}"
            time.sleep(0.1)
        assert s["component"] == "ghes"
        assert s["sections"]["ghes"]["status"] == "applied"
        assert httpx.get(
            f"{stack.control}/__admin/entities/ghes/repos/acme/added-by-config").status_code == 200
        out = httpx.post(f"{stack.control}/__admin/reconcile").json()
        assert set(out["components"]) == {"ghes", "mocks"} and out["failed"] == {}
        assert out["components"]["ghes"]["generation"] == "gen-2"

        (config / "ghes.yaml").write_text("users: [ {login: x, bogus: 1} ]\n")
        out = httpx.post(f"{stack.control}/__admin/reconcile").json()
        assert out["components"]["ghes"]["sections"]["ghes"]["status"] == "rejected"
    finally:
        (config / "ghes.yaml").write_text(original)
        (config / ".generation").write_text("gen-3\n")
        httpx.post(f"{stack.control}/__admin/reconcile")
    stack.seed_refs = {r["full_name"]: r["refs"]
                       for r in GhesAdmin(stack.url("ghes")).repos()}


def test_zz_sigterm_shuts_every_process_down_cleanly(stack: Stack) -> None:
    httpx.post(f"{stack.url('mocks')}/_/items/v1/items", json={"last": True})
    for name in ("ghes", "mocks", "control"):  # components first: their sinks flush
        assert stack.procs[name].terminate() == 0, stack.procs[name].log.read_text()
        assert any(line["msg"] == "stopped" for line in stack.procs[name].log_lines())
    journal = (stack.ws["data"] / "journal.jsonl").read_text().splitlines()
    assert '"last":true' in journal[-1] or any('"last":true' in line for line in journal[-3:])
    assert read_watermark(stack.ws["state"]) == len(journal)  # projector flushed on stop
