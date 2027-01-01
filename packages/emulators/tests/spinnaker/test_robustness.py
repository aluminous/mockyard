"""Emulator robustness: errors outside a task, resets that straddle running work, all-or-nothing
config reloads, Gate-shaped 500s, URL functions served by the same event loop."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes.cli import free_port, uvicorn_config
from mockyard_emulators.spinnaker.app import SpinnakerEmulator
from mockyard_emulators.spinnaker.clock import VirtualClock
from mockyard_emulators.spinnaker.config import SpinnakerConfig
from mockyard_emulators.spinnaker.deployer import RecordingDeployer
from mockyard_emulators.spinnaker.echo import EVENTS_KEPT, EchoPublisher
from mockyard_emulators.spinnaker.model import Task
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult
from parity.sink import GoldenSink

from .harness import Harness, running
from .test_units import TEMPLATE, run_plain, statuses, wait_stage


@pytest.fixture
def h() -> Any:
    with running(scale=0.01) as harness:
        yield harness


# ------------------------------------------------------------ errors outside run_task


class _TasksRaise(StageType):
    type = "boomTasks"

    def tasks(self, stage: Any) -> list[Task]:
        raise RuntimeError("no task list")


class _ResultRaises(StageType):
    type = "boomResult"
    task_defs = (TaskDef("boom", "test.Boom"),)

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        result = TaskResult.ok()
        result.context = 42  # type: ignore[assignment] - applying it raises TypeError
        return result


@pytest.mark.parametrize(("stage_type", "error"), [
    (_TasksRaise(), "RuntimeError: no task list"),
    (_ResultRaises(), "TypeError"),
])
def test_emulator_error_outside_run_task_fails_the_execution(
        h: Harness, stage_type: StageType, error: str) -> None:
    h.emu.executor.registry.register(stage_type)
    ex = run_plain(h, f"err-{stage_type.type}", [
        wait_stage("0", "First"),
        {"refId": "1", "requisiteStageRefIds": ["0"], "type": stage_type.type, "name": "Boom"},
        wait_stage("2", "Sibling", waitTime=30), wait_stage("3", "After", ["1"])])
    st = statuses(ex)
    assert ex["status"] == "TERMINAL"
    assert st == {"0": "SUCCEEDED", "1": "TERMINAL", "2": "CANCELED", "3": "NOT_STARTED"}, st
    boom = ex["stages"][1]
    details = boom["context"]["exception"]["details"]
    assert details["error"] == "Mockyard emulator error"
    assert details["errors"][0].startswith(error)
    assert all(t["status"] != "RUNNING" for t in boom["tasks"])


# ------------------------------------------------------------ reset straddling work


class _BlockingDeployer(RecordingDeployer):
    """``apply`` blocks until canceled (a kubectl call the reset interrupts)."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()

    async def apply(self, account: Any, manifest: dict[str, Any]) -> Any:
        self.entered.set()
        await asyncio.Event().wait()


def test_reset_deletes_an_object_whose_apply_it_interrupted() -> None:
    deployer = _BlockingDeployer()
    with running(scale=0.01, deployer=deployer) as h:
        h.ensure_app()
        h.save_pipeline({"application": "refapp", "name": "blocked", "stages": [{
            "refId": "1", "requisiteStageRefIds": [], "type": "deployManifest", "name": "D",
            "account": "target-a", "cloudProvider": "kubernetes", "source": "text",
            "moniker": {"app": "refapp"}, "manifests": [{
                "apiVersion": "v1", "kind": "ConfigMap", "data": {"a": "b"},
                "metadata": {"name": "cm", "namespace": "ns", "annotations": {
                    "strategy.spinnaker.io/versioned": "false"}}}]}]})
        h.trigger("refapp", "blocked", {})
        assert deployer.entered.wait(30)
        h.reset()
        assert ("target-a", "ConfigMap", "ns", "cm") in deployer.deleted_log
        assert h.gate.get("/__spinnaker/applied").json()["applied"] == []


def _sleepers(h: Harness) -> int:
    return sum(1 for _, _, fut in h.clock._heap if fut is not None and not fut.done())


def test_writes_of_requests_that_straddle_a_reset_are_dropped(h: Harness) -> None:
    h.ensure_app()
    base = _sleepers(h)
    # emulated time stops before any of the three requests' waits end
    h.clock.limit = h.clock.now() + 0.1
    answers: dict[str, httpx.Response] = {}

    def post(key: str, path: str, body: dict[str, Any]) -> None:
        with httpx.Client(base_url=h.url, timeout=60) as client:
            answers[key] = client.post(path, json=body)

    threads = [threading.Thread(target=post, args=args) for args in [
        ("pipeline", "/pipelines", {"application": "refapp", "name": "old", "stages": []}),
        ("template", "/v2/pipelineTemplates/create", dict(TEMPLATE, id="old-template")),
        ("app", "/applications/oldapp/tasks", {"job": [{
            "type": "createApplication", "application": {"name": "oldapp"}}]}),
    ]]
    for t in threads:
        t.start()
    h.wait(lambda: "app" in answers and _sleepers(h) >= base + 3, "requests waiting")
    h.reset()
    h.clock.limit = None
    for t in threads:
        t.join(60)
    # answered as accepted saves ...
    assert answers["pipeline"].status_code == 200 and answers["pipeline"].content == b""
    assert answers["template"].json()["status"] == "SUCCEEDED"
    task_id = answers["app"].json()["ref"].rsplit("/", 1)[-1]
    # ... but nothing of the old epoch exists in the new one
    store = h.emu.store
    assert store.find_pipeline("refapp", "old") is None
    assert store.template("old-template") is None
    assert answers["template"].json()["id"] not in store.tasks
    assert "oldapp" not in store.applications and task_id not in store.tasks
    assert not h.emu.background
    assert h.gate.get("/applications/oldapp").status_code == 404


def test_application_delete_with_a_name_that_needs_quoting(h: Harness) -> None:
    h.ensure_app("my app")
    ref = h.gate.post("/applications/my app/tasks", json={"job": [{
        "type": "deleteApplication", "application": {"name": "my app"}}]}).json()["ref"]
    task = h.wait(lambda: (t := h.gate.get(ref).json())["status"] == "SUCCEEDED" and t,
                  "delete task")
    assert task["status"] == "SUCCEEDED"
    assert h.gate.get("/applications/my app").status_code == 404


# ------------------------------------------------------------ config reload


GOOD_PLUGIN = ("from mockyard_emulators.spinnaker.plugins import stage\n"
               "@stage('runJobManifest')\n"
               "def run_job(ctx):\n"
               "    return {'outputs': {'ran': True}}\n")


def _config(tmp_path: Path, account: str) -> Path:
    cfg = tmp_path / "config"
    (cfg / "spinnaker" / "plugins").mkdir(parents=True, exist_ok=True)
    (cfg / "spinnaker" / "accounts.yaml").write_text(
        f"deployer: recording\naccounts: [{{name: {account}}}]\n")
    return cfg


def test_rejected_reload_keeps_the_previous_config_and_plugins(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "target-a")
    (cfg / "spinnaker" / "plugins" / "job.py").write_text(GOOD_PLUGIN)
    with running(scale=0.01, config_dir=cfg) as h:
        _config(tmp_path, "target-z")
        (cfg / "spinnaker" / "plugins" / "job.py").write_text("def broken(:\n")
        status = h.gate.post("/__spinnaker/reconcile").json()
        assert status["sections"]["spinnaker"]["status"] == "rejected"
        assert h.emu.config.accounts.names == ["target-a"]
        assert h.emu.registry is h.emu.executor.registry
        job = {"refId": "1", "requisiteStageRefIds": [], "type": "runJobManifest",
               "name": "Job"}
        report = h.gate.post("/__spinnaker/check", json={
            "application": "refapp", "name": "p", "stages": [job]}).json()
        assert report["supported"], report["unsupported"]
        ex = run_plain(h, "p", [job])
        assert ex["status"] == "SUCCEEDED" and ex["stages"][0]["outputs"] == {"ran": True}


def test_reload_keeps_an_unchanged_recording_deployer(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "target-a")
    emu = SpinnakerEmulator(ControlRuntime.create().sink("spinnaker"), config_dir=cfg)
    deployer = emu.deployer
    assert isinstance(deployer, RecordingDeployer)
    deployer.seed("target-a", [{"apiVersion": "v1", "kind": "ConfigMap",
                                "metadata": {"name": "c", "namespace": "ns"}}])
    (cfg / "spinnaker" / "spinnaker.yaml").write_text("timing: {scale: 0.5}\n")
    emu._load_section(cfg / "spinnaker")
    assert emu.config.timing.scale == 0.5
    assert emu.deployer is deployer and deployer.objects["target-a"]
    (cfg / "spinnaker" / "accounts.yaml").write_text(
        "accounts: [{name: target-a, kubeconfig: /nowhere}]\n")
    emu._load_section(cfg / "spinnaker")
    assert type(emu.deployer).__name__ == "KubectlDeployer"


def test_echo_follows_a_reloaded_endpoint_list(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "target-a")
    echo = cfg / "spinnaker" / "echo.yaml"
    with GoldenSink(0.0, hold_at=20.0) as sink:
        echo.write_text(f"endpoints: [{{url: '{sink.url}/echo/a'}}]\n")
        with running(scale=0.01, config_dir=cfg, sink=sink) as h:
            first = run_plain(h, "one", [wait_stage("1", "w")])
            echo.write_text(f"endpoints: [{{url: '{sink.url}/echo/b'}}, "
                            f"{{url: '{sink.url}/echo/c'}}]\n")
            assert h.gate.post("/__spinnaker/reconcile").json()["sections"]["spinnaker"][
                "status"] == "applied"
            second = run_plain(h, "two", [wait_stage("1", "w")])  # drains, too

            def paths(ex: dict[str, Any]) -> set[str]:
                return {r["path"] for r in sink.requests if r["bodyJson"] and (
                    r["bodyJson"]["content"].get("executionId") == ex["id"])}

            assert paths(first) == {"/echo/a/"}
            assert paths(second) == {"/echo/b/", "/echo/c/"}


# ------------------------------------------------------------ Gate errors, Echo memory


@pytest.mark.parametrize("case", ["job-object", "stages-of-numbers"])
def test_unexpected_handler_error_is_a_gate_shaped_500(h: Harness, case: str) -> None:
    if case == "job-object":
        resp = h.gate.post("/applications/x/tasks", json={"job": {"type": "createApplication"}})
    else:
        h.ensure_app()
        h.emu.store.put_pipeline({"id": "bad", "application": "refapp", "name": "bad",
                                  "stages": [1]})
        resp = h.gate.post("/pipelines/refapp/bad", json={})
    assert resp.status_code == 500
    assert resp.headers["content-type"] == "application/json;charset=UTF-8"
    assert resp.headers["x-spinnaker-request-id"]
    body = resp.json()
    assert body["status"] == 500 and body["error"] == "Internal Server Error"
    assert body["message"].startswith("Mockyard emulator error: ")


def test_echo_keeps_the_most_recent_events_only() -> None:
    cfg = SpinnakerConfig()
    pub = EchoPublisher(cfg.echo, cfg.timing, ControlRuntime.create().sink("spinnaker"),
                        None, None)
    from mockyard_emulators.spinnaker.model import Execution

    ex = Execution(id="e", application="a", name="p", stages=[], trigger={},
                   pipeline_config_id=None, build_time=0, allowed_accounts=[])
    for _ in range(EVENTS_KEPT + 10):
        pub.on_event("pipeline:starting", ex)
    assert len(pub.events) == EVENTS_KEPT


# ------------------------------------------------------------ URL functions, one loop


def test_url_function_served_by_the_same_event_loop(tmp_path: Path) -> None:
    """``mockyard serve all``: the emulator and the server an expression fetches from share
    one event loop. The fetch runs in a worker thread, so the loop can answer it."""

    async def data_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = json.dumps({"greeting": "hello"}).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    cfg = SpinnakerConfig()
    emu = SpinnakerEmulator(ControlRuntime.create().sink("spinnaker"), config=cfg,
                            deployer=RecordingDeployer(), scale=0.01, clock=VirtualClock(),
                            io_timeout=3.0)

    async def scenario() -> dict[str, Any]:
        ports = free_port("127.0.0.1"), free_port("127.0.0.1")
        servers = [uvicorn.Server(uvicorn_config(app, "127.0.0.1", port))
                   for app, port in zip((emu, data_app), ports, strict=True)]
        tasks = [asyncio.create_task(s.serve()) for s in servers]
        try:
            while not all(s.started for s in servers):
                await asyncio.sleep(0.01)
            url = f"http://127.0.0.1:{ports[1]}/data"
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{ports[0]}",
                                         timeout=60) as gate:
                await gate.post("/applications/refapp/tasks", json={"job": [{
                    "type": "createApplication", "application": {"name": "refapp"}}]})
                assert (await gate.post("/pipelines", json={
                    "application": "refapp", "name": "fetch", "stages": [{
                        "refId": "1", "requisiteStageRefIds": [], "type": "evaluateVariables",
                        "name": "Fetch", "variables": [{
                            "key": "greeting",
                            "value": f"${{#jsonFromUrl('{url}')['greeting']}}"}]}]})
                        ).status_code == 200
                while not (await gate.get("/applications/refapp/pipelineConfigs/fetch")
                           ).status_code == 200:
                    await asyncio.sleep(0.01)
                ref = (await gate.post("/pipelines/refapp/fetch", json={})).json()["ref"]
                eid = ref.rsplit("/", 1)[-1]
                resp = await gate.get(f"/__spinnaker/executions/{eid}/wait",
                                      params={"settled": "1", "timeout": "30"})
                return dict(resp.json())
        finally:
            for s in servers:
                s.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)

    started = time.monotonic()
    ex = asyncio.run(asyncio.wait_for(scenario(), 60))
    assert time.monotonic() - started < 8.0
    assert ex["status"] == "SUCCEEDED", ex["stages"][0]["context"]
    assert ex["stages"][0]["outputs"] == {"greeting": "hello"}


def test_concurrent_first_requests_start_the_emulator_once(tmp_path: Path) -> None:
    emu = SpinnakerEmulator(ControlRuntime.create().sink("spinnaker"),
                            config_dir=_config(tmp_path, "target-a"))
    seeded = []
    emu.seed = lambda: seeded.append(1)  # type: ignore[method-assign]

    async def both() -> None:
        await asyncio.gather(emu.start(), emu.start())
        await emu.stop()

    asyncio.run(both())
    assert seeded == [1]
