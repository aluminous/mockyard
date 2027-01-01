"""Running the emulator in-process for tests: HTTP server thread, journal, local sink."""

from __future__ import annotations

import copy
import json
import socket
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import yaml

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes.cli import BackgroundGhes
from mockyard_emulators.spinnaker.app import SpinnakerEmulator
from mockyard_emulators.spinnaker.clock import VirtualClock
from mockyard_emulators.spinnaker.config import (
    Accounts,
    ArtifactAccount,
    EchoConfig,
    EchoEndpoint,
    KubeAccount,
    SpinnakerConfig,
)
from mockyard_emulators.spinnaker.deployer import RecordingDeployer
from mockyard_emulators.spinnaker.model import COMPLETED
from parity.sink import GoldenSink

ROOT = Path(__file__).resolve().parents[4]
FIX = ROOT / "fixtures" / "spinnaker" / "1.25.4"
SINK_SVC = "http://golden-sink.golden.svc.cluster.local:8080"
SINK_DOWN = "http://golden-sink-down.golden.svc.cluster.local:8080"
GITEA = "http://gitea.harness-system.svc.cluster.local:3000"
KINDS = ["namespace", "pod", "replicaSet", "service", "configMap", "secret", "deployment",
         "Rollout.argoproj.io", "VirtualService.networking.istio.io"]
"""The capture's account ``kinds`` (versions/spinnaker-config.yaml)."""


def fixture(path: str) -> Any:
    return json.loads((FIX / path).read_text())


def exchange(path: str) -> dict[str, Any]:
    return dict(fixture(path))


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def golden_config(sink_url: str, *, scale: float, kinds: bool = True,
                  echo: bool = True, toggle_retry: int = 3) -> SpinnakerConfig:
    """The capture's configuration (versions/spinnaker-config.yaml) pointed at ``sink_url``:
    accounts target-a/target-b with the recorded kinds, four Echo endpoints."""
    cfg = SpinnakerConfig()
    cfg.timing.scale = scale
    cfg.accounts = Accounts(
        kubernetes=[KubeAccount("target-a", kinds=list(KINDS) if kinds else None),
                    KubeAccount("target-b", kinds=list(KINDS) if kinds else None)],
        artifacts=[ArtifactAccount("no-auth-http-account", "http"),
                   ArtifactAccount("embedded-artifact", "embedded")])
    if echo:
        cfg.echo = EchoConfig([
            EchoEndpoint(f"{sink_url}/echo/plain"),
            EchoEndpoint(f"{sink_url}/echo/wrap", wrap=True),
            EchoEndpoint(f"{sink_url}/echo/flatten", flatten=True),
            EchoEndpoint(f"{sink_url}/echo/toggle", retry_count=toggle_retry),
        ])
    return cfg


class Harness:
    def __init__(self, emu: SpinnakerEmulator, runtime: ControlRuntime, url: str,
                 sink: GoldenSink, down: str) -> None:
        self.emu = emu
        self.runtime = runtime
        self.url = url
        self.sink = sink
        self.down = down
        self.gate = httpx.Client(base_url=url, timeout=60)
        self.clock = emu.config.timing.clock
        self.states: dict[str, list[tuple[Any, ...]]] = {}
        store = emu.store
        original = store.execution_changed

        def recording(execution: Any, *, now: bool = False) -> None:
            body = execution.to_json()
            state = (body["status"], tuple(
                (s["refId"], s["status"], tuple((t["name"], t["status"]) for t in s["tasks"]))
                for s in body["stages"]))
            seen = self.states.setdefault(execution.id, [])
            if not seen or seen[-1] != state:
                seen.append(state)
            original(execution, now=now)

        store.execution_changed = recording  # type: ignore[method-assign]
        added = store.add_execution

        self.first_snapshots: dict[str, dict[str, Any]] = {}

        def adding(execution: Any) -> None:
            self.first_snapshots[execution.id] = copy.deepcopy(execution.to_json())
            added(execution)
            recording(execution, now=True)

        store.add_execution = adding  # type: ignore[method-assign]

    # -- inputs

    def rewrite(self, value: Any) -> Any:
        """Point capture URLs at the local sink (Gitea paths are served from ``sink.files``)."""
        text = json.dumps(value)
        text = text.replace(SINK_DOWN, self.down).replace(SINK_SVC, self.sink.url)
        text = text.replace(GITEA, self.sink.url)
        return json.loads(text)

    def serve_manifests(self, url: str, manifests: list[Mapping[str, Any]] | str) -> None:
        path = self.rewrite(url).replace(self.sink.url, "")
        text = manifests if isinstance(manifests, str) else yaml.safe_dump_all(
            [dict(m) for m in manifests], sort_keys=False)
        self.sink.files[path] = text

    # -- Gate

    def ensure_app(self, app: str = "refapp") -> None:
        if self.gate.get(f"/applications/{app}").status_code == 200:
            return
        self.gate.post(f"/applications/{app}/tasks", json={"job": [{
            "type": "createApplication", "application": {
                "name": app, "email": "golden@example.invalid", "cloudProviders": "kubernetes",
                "instancePort": 80}, "user": "golden"}], "application": app,
            "description": f"Create Application: {app}"})
        self.wait(lambda: self.gate.get(f"/applications/{app}").status_code == 200, "app")

    def save_template(self, template: Mapping[str, Any]) -> dict[str, Any]:
        tid = template["id"]
        exists = self.gate.get(f"/v2/pipelineTemplates/{tid}").status_code == 200
        path = f"/v2/pipelineTemplates/update/{tid}" if exists else "/v2/pipelineTemplates/create"
        task = self.gate.post(path, json=dict(template)).json()
        assert task["status"] == "SUCCEEDED", task
        return dict(task)

    def save_pipeline(self, pipeline: Mapping[str, Any]) -> dict[str, Any]:
        body = copy.deepcopy(dict(pipeline))
        app, name = body["application"], body["name"]
        cur = self.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
        if cur.status_code == 200 and cur.content:
            body["id"] = cur.json()["id"]
        else:
            body.pop("id", None)
        resp = self.gate.post("/pipelines", json=body)
        assert resp.status_code == 200, resp.text

        def visible() -> Any:
            r = self.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
            return r.json() if r.status_code == 200 and r.content else None

        return dict(self.wait(visible, f"pipeline {name}"))

    def trigger(self, app: str, name: str, body: Mapping[str, Any] | None) -> str:
        resp = self.gate.post(f"/pipelines/{app}/{name}", json=body) if body is not None \
            else self.gate.post(f"/pipelines/{app}/{name}")
        assert resp.status_code == 202, resp.text
        return str(resp.json()["ref"].rsplit("/", 1)[-1])

    def finish(self, execution_id: str, timeout: float = 60.0) -> dict[str, Any]:
        """Wait until the execution ended and settled: siblings canceled, background jobs
        done, final events emitted and delivered (an explicit synchronisation point, not a
        sleep)."""
        resp = self.gate.get(f"/__spinnaker/executions/{execution_id}/wait",
                             params={"settled": "1", "timeout": str(timeout)},
                             timeout=timeout + 10)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] in COMPLETED
        self.drain()
        return dict(self.gate.get(f"/pipelines/{execution_id}").json())

    def drain(self) -> None:
        resp = httpx.post(f"{self.url}/__spinnaker/echo/drain?timeout=30", timeout=40)
        assert resp.json()["drained"]

    @staticmethod
    def wait(probe: Any, what: str, timeout: float = 30.0) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.01)

    def reset(self) -> None:
        resp = httpx.post(f"{self.url}/__spinnaker/reset", timeout=60)
        assert resp.status_code == 200, resp.text
        self.sink.clear()

    def close(self) -> None:
        self.gate.close()


IO_TIMEOUT = 3.0
"""Real seconds for one HTTP call in tests. Emulated time stands still during real I/O
(virtual clock), so this only has to exceed the slowest real request under load; the
sink's "slow" answers at or beyond the 20 s read timeout never come (see sink.py)."""


@contextmanager
def running(config: SpinnakerConfig | None = None, *, scale: float = 0.01,
            deployer: Any = None, config_dir: Path | None = None,
            sink: GoldenSink | None = None) -> Iterator[Harness]:
    """The emulator on a :class:`VirtualClock` (emulated time advances only when the
    emulator is idle), a sink that answers at once, real I/O bounded by ``IO_TIMEOUT``.
    ``scale`` only matters for the few real-time paths left (connect timeouts)."""
    own_sink = sink is None
    sink = sink or GoldenSink(0.0, hold_at=20.0)
    if own_sink:
        sink.__enter__()
    try:
        runtime = ControlRuntime.create()
        cfg = config if config is not None else (None if config_dir else golden_config(
            sink.url, scale=scale))
        clock = VirtualClock()
        emu = SpinnakerEmulator(runtime.sink("spinnaker"), config=cfg, config_dir=config_dir,
                                deployer=deployer if deployer is not None
                                else RecordingDeployer(), scale=scale, clock=clock,
                                io_timeout=IO_TIMEOUT)
        with BackgroundGhes(emu) as srv:
            h = Harness(emu, runtime, srv.url, sink, f"http://127.0.0.1:{closed_port()}")
            try:
                yield h
            finally:
                h.close()
    finally:
        if own_sink:
            sink.__exit__(None, None, None)
