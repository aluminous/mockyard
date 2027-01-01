"""The admin routes that let a harness steer the emulator over HTTP alone: the clock, the
recording deployer's set-up and an event for every status change."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes.cli import BackgroundGhes
from mockyard_emulators.spinnaker.app import SpinnakerEmulator


def config_dir(tmp_path: Path, timing: str) -> Path:
    root = tmp_path / "config" / "spinnaker"
    (root / "pipelines").mkdir(parents=True)
    (root / "spinnaker.yaml").write_text(f"timing: {timing}\n")
    (root / "accounts.yaml").write_text("deployer: recording\naccounts: [{name: target-a}]\n")
    (root / "applications.yaml").write_text("applications: [app]\n")
    for name, stage in {
        "wait": {"type": "wait", "waitTime": 60},
        "job": {"type": "runJobManifest", "alias": "runJob", "account": "target-a",
                "cloudProvider": "kubernetes", "source": "text",
                "manifest": {"apiVersion": "batch/v1", "kind": "Job",
                             "metadata": {"name": "check", "namespace": "ns"},
                             "spec": {"template": {"spec": {"containers": [
                                 {"name": "c", "image": "busybox"}]}}}}},
        "deploy": {"type": "deployManifest", "account": "target-a",
                   "cloudProvider": "kubernetes", "source": "text",
                   "moniker": {"app": "app"},
                   "manifests": [{"apiVersion": "v1", "kind": "Service",
                                  "metadata": {"name": "svc", "namespace": "ns"}}]},
    }.items():
        (root / "pipelines" / f"{name}.json").write_text(json.dumps({
            "application": "app", "name": name,
            "stages": [{"refId": "1", "requisiteStageRefIds": [], "name": name, **stage}]}))
    return tmp_path / "config"


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[httpx.Client, SpinnakerEmulator, ControlRuntime]]:
    runtime = ControlRuntime.create()
    emu = SpinnakerEmulator(runtime.sink("spinnaker"),
                            config_dir=config_dir(tmp_path, "{clock: virtual, io_timeout: 3}"))
    with BackgroundGhes(emu) as srv, httpx.Client(base_url=srv.url, timeout=60) as gate:
        yield gate, emu, runtime


def trigger(gate: httpx.Client, name: str) -> str:
    resp = gate.post(f"/pipelines/app/{name}", json={"type": "manual"})
    assert resp.status_code == 202, resp.text
    return str(resp.json()["ref"].rsplit("/", 1)[-1])


def finish(gate: httpx.Client, eid: str) -> dict[str, Any]:
    resp = gate.get(f"/__spinnaker/executions/{eid}/wait?settled=1&timeout=20")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def test_clock_hold_advance_release(served: Any) -> None:
    gate, _, _ = served
    held = gate.put("/__spinnaker/clock", json={"hold": True}).json()
    assert held["held_at"] == held["now"]
    eid = trigger(gate, "wait")
    assert gate.get(f"/pipelines/{eid}").json()["stages"][0]["status"] == "NOT_STARTED"
    # exactly 30 s further, however little there is to do on the way
    at = gate.post("/__spinnaker/clock", json={"advance": 30}).json()
    assert at["now"] == at["held_at"] == held["now"] + 30
    assert gate.get(f"/pipelines/{eid}").json()["stages"][0]["status"] == "RUNNING"
    assert gate.get("/__spinnaker/clock").json() == at
    assert gate.put("/__spinnaker/clock", json={"hold": False}).json()["held_at"] is None
    assert finish(gate, eid)["status"] == "SUCCEEDED"


def test_clock_refusals(served: Any, tmp_path: Path) -> None:
    gate, _, _ = served
    for body in ({}, {"hold": "yes"}, [], {"advance": 1}):
        assert gate.put("/__spinnaker/clock", json=body).status_code == 400, body
    assert gate.post("/__spinnaker/clock", json={"advance": "x"}).status_code == 400
    emu = SpinnakerEmulator(ControlRuntime.create().sink("spinnaker"),
                            config_dir=config_dir(tmp_path / "real", "{scale: 0.01}"))
    with BackgroundGhes(emu) as srv:
        resp = httpx.put(f"{srv.url}/__spinnaker/clock", json={"hold": True})
    assert resp.status_code == 409 and "timing.clock" in resp.json()["error"]


def test_a_config_reload_keeps_the_running_clock(served: Any) -> None:
    gate, emu, _ = served
    eid = trigger(gate, "wait")
    clock = emu.config.timing.clock
    path = emu.config_dir / "spinnaker" / "spinnaker.yaml"
    path.write_text("timing: {clock: virtual, io_timeout: 4}\n")
    assert gate.post("/__spinnaker/reconcile").status_code == 200
    assert emu.config.timing.io_timeout == 4 and emu.config.timing.clock is clock
    assert finish(gate, eid)["status"] == "SUCCEEDED"


def test_deployer_set_up(served: Any) -> None:
    gate, _, _ = served
    existing = {"apiVersion": "v1", "kind": "ConfigMap",
                "metadata": {"name": "old", "namespace": "ns"}}
    resp = gate.put("/__spinnaker/deployer", json={
        "objects": {"target-a": [existing]}, "namespaces": {"target-a": ["ns"]},
        "jobs": {"check": {"state": "Failed", "logs": "boom"}}})
    assert resp.json() == {"target-a": [existing]}
    assert finish(gate, trigger(gate, "job"))["status"] == "TERMINAL"
    assert finish(gate, trigger(gate, "deploy"))["status"] == "SUCCEEDED"
    # a set-up starts over: no objects, no Job outcomes, and now no such namespace
    assert gate.put("/__spinnaker/deployer", json={"namespaces": {}}).json() == {}
    assert finish(gate, trigger(gate, "deploy"))["status"] == "TERMINAL"
    assert gate.put("/__spinnaker/deployer", json={}).json() == {}
    assert finish(gate, trigger(gate, "job"))["status"] == "SUCCEEDED"
    for bad in ({"nope": 1}, {"jobs": {"check": {"state": "Odd"}}}, []):
        assert gate.put("/__spinnaker/deployer", json=bad).status_code == 400, bad


def test_every_status_change_is_an_event(served: Any) -> None:
    gate, _, runtime = served
    eid = trigger(gate, "wait")
    finish(gate, eid)
    got = [e.data for e in runtime.journal.read(0, 10_000)
           if e.kind == "spinnaker.execution.status" and e.data["id"] == eid]
    assert [(d["status"], d["stages"][0]["status"], [t[1] for t in d["stages"][0]["tasks"]])
            for d in got] == [
        ("NOT_STARTED", "NOT_STARTED", []), ("RUNNING", "NOT_STARTED", []),
        ("RUNNING", "RUNNING", ["NOT_STARTED"]), ("RUNNING", "RUNNING", ["RUNNING"]),
        ("RUNNING", "RUNNING", ["SUCCEEDED"]), ("RUNNING", "SUCCEEDED", ["SUCCEEDED"]),
        ("SUCCEEDED", "SUCCEEDED", ["SUCCEEDED"])]
