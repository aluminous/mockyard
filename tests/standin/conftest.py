"""In-process stack for the stand-in tests: the real GHES emulator (seeded from
``examples/standin/config``), the fake Gate, a fake Kubernetes API with two clusters, and the
stand-in itself, each served by uvicorn on a thread. Everything is reset before each test."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest

from mockyard.standin import Clock, create_app, load_config
from mockyard_emulators.core.app import ControlRuntime, free_port
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin

from .fakes import FakeGate, FakeKube, SpinnakerDriver, kubeconfig

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "standin"
APP_ID = 301
ADMIN_TOKEN = "ghp_admin_standin_0001"
SECRET = "whsec-standin"
TOKENS = {"cluster-a": "token-a", "cluster-b": "token-b"}
CONTEXTS = {"target-a": "cluster-a", "target-b": "cluster-b"}
NAMESPACE = "release-app"
T = TypeVar("T")


class TestClock(Clock):
    """Real time plus an offset tests can advance (release timeouts)."""

    def __init__(self) -> None:
        self.offset = 0.0

    def now(self) -> float:
        return time.time() + self.offset

    def monotonic(self) -> float:
        return time.monotonic() + self.offset


@dataclass
class Stack:
    ghes_url: str
    standin_url: str
    gate: FakeGate
    kube: FakeKube
    clock: TestClock
    kubeconfig: Path
    kube_url: str
    admin: GhesAdmin
    http: httpx.Client
    driver: SpinnakerDriver

    # -------------------------------------------------------------- helpers

    def wait(self, probe: Callable[[], T | None], what: str, timeout: float = 10.0) -> T:
        deadline = time.monotonic() + timeout
        last: Any = None
        while time.monotonic() < deadline:
            last = probe()
            if last:
                return last
            time.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what}; last: {last!r}")

    def releases(self) -> list[dict[str, Any]]:
        return self.http.get("/releases").json()["releases"]

    def release(self, rid: str) -> dict[str, Any]:
        resp = self.http.get(f"/releases/{rid}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def wait_state(self, rid: str, state: str, timeout: float = 10.0) -> dict[str, Any]:
        def probe() -> dict[str, Any] | None:
            rel = self.release(rid)
            if rel["state"] == state:
                return rel
            if rel["state"] in ("rolled_out", "failed") and state != rel["state"]:
                raise AssertionError(f"release {rid} ended {rel['state']}: {rel['reason']}")
            return None
        return self.wait(probe, f"release {rid} in state {state}", timeout)

    def wait_execution(self, count: int = 1):  # noqa: ANN201
        return self.wait(lambda: self.gate.execution_list()[count - 1]
                         if len(self.gate.execution_list()) >= count else None,
                         f"{count} execution(s) at the fake Gate")

    def merge_change(self, branch: str = "feature", revision: str = "2") -> dict[str, Any]:
        """Open and merge a PR changing the Rollout; returns the merged pull request."""
        path = "manifests/rollout.yaml"
        text = (EXAMPLES / "config/ghes/repos/acme/release-app" / path).read_text()
        text = text.replace('revision: "1"', f'revision: "{revision}"')
        self.admin.create_branch("acme", "release-app", branch)
        self.admin.commit_files("acme", "release-app", {path: text}, branch=branch,
                                message=f"Roll out revision {revision}")
        pr = self.admin.open_pr("acme", "release-app", head=branch,
                                title=f"Revision {revision}")
        self.admin.merge_pr("acme", "release-app", pr["number"])
        return self.admin.api("GET", f"/repos/acme/release-app/pulls/{pr['number']}")

    def released(self) -> dict[str, Any]:
        """The single release started by the last merge."""
        rels = self.wait(lambda: self.releases(), "a release")
        assert len(rels) == 1, rels
        return rels[0]

    def set_rollouts(self, phase_a: str, phase_b: str, **kw: Any) -> None:
        from .fakes import rollout

        self.kube.put("cluster-a", rollout("release-app", NAMESPACE, phase_a, **kw))
        self.kube.put("cluster-b", rollout("release-app", NAMESPACE, phase_b, **kw))

    def comments(self, number: int) -> list[str]:
        found = self.admin.api("GET", f"/repos/acme/release-app/issues/{number}/comments")
        return [c["body"] for c in found]


def _serve(app: Any, port: int | None = None) -> BackgroundGhes:
    return BackgroundGhes(app, port=port)


@pytest.fixture(scope="session")
def stack_base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    tmp = tmp_path_factory.mktemp("standin")
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=tmp / "ghes-data", sink=runtime.sink("ghes"),
                            config_dir=EXAMPLES / "config")
    gate, kube = FakeGate(), FakeKube(TOKENS)
    clock = TestClock()
    with _serve(build_local_app(runtime, emulator)) as ghes, _serve(gate.app()) as gate_srv, \
            _serve(kube.app()) as kube_srv:
        kc = tmp / "kubeconfig"
        kc.write_text(kubeconfig(kube_srv.url, TOKENS, CONTEXTS))
        port = free_port()
        standin_url = f"http://127.0.0.1:{port}"
        cfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
            "public_url": standin_url,
            "github": {"api_url": ghes.url + "/api/v3", "web_url": ghes.url},
            "gate": {"url": gate_srv.url, "visibility_timeout": 0.5, "poll_interval": 0.01},
            "kube": {"kubeconfig": str(kc)},
            "http": {"timeout": 5, "retries": 2, "backoff": 0.01},
            "reconcile_interval": 0.02,
            "release_timeout": 300,
        })
        with _serve(create_app(cfg, clock=clock), port=port), \
                GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin, \
                httpx.Client(base_url=standin_url, timeout=10) as http:
            driver = SpinnakerDriver(gate, standin_url)
            try:
                yield Stack(ghes.url, standin_url, gate, kube, clock, kc, kube_srv.url, admin,
                            http, driver)
            finally:
                driver.close()


@pytest.fixture
def stack(stack_base: Stack) -> Iterator[Stack]:
    s = stack_base
    s.admin.reset()
    s.gate.reset()
    s.kube.reset()
    s.clock.offset = 0.0
    s.kubeconfig.write_text(kubeconfig(s.kube_url, TOKENS, CONTEXTS))
    assert s.http.post("/admin/reset").status_code == 200
    s.admin.set_app_webhook(APP_ID, s.standin_url + "/github/webhook")
    yield s
    s.admin.drain_webhooks(5)
