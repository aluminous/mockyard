"""Emulators in the hub, the yard cluster backend and the stand-in API, environment `m2`.

Three modern clusters from `examples/topologies/hub-emulators.yaml` (a copy with absolute paths
and a writable copy of the mocks folder, so the hot-reload test can edit a mock).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml
from live_support import (
    EXAMPLES,
    REPO,
    canary_scenario,
    leftovers,
    parallel,
    run_pod,
    undeclared_by_cluster,
    vm_memory_mib,
)

from mockyard.cluster import Environment
from mockyard.cluster.probe import PROBE_POD
from mockyard.core.naming import SYSTEM_NAMESPACE
from mockyard.testing import Yard, YardSession
from mockyard.testing.backend import ClusterBackend, Endpoints

pytestmark = [pytest.mark.live, pytest.mark.timeout(1800)]

GIT_IMAGE = "docker.io/alpine/git:v2.47.2"
ENV = os.environ.get("MOCKYARD_M2_ENV", "m2")
GHES = "ghes.acme.test"


def make_topology(dest: Path) -> Path:
    data = yaml.safe_load((EXAMPLES / "hub-emulators.yaml").read_text())
    data["name"] = ENV
    mocks = dest / "mocks"
    shutil.copytree(EXAMPLES / "mocks", mocks)
    data["mounts"]["mocks"] = str(mocks)
    data["emulators"]["config"] = str((EXAMPLES / data["emulators"]["config"]).resolve())
    data["images"].append({"ref": GIT_IMAGE, "clusters": ["hub", "target-a"]})
    for item in data["hub_setup"]:
        if "configmap" in item:
            item["configmap"]["files"] = {
                k: str((EXAMPLES / v).resolve()) for k, v in item["configmap"]["files"].items()
            }
    data["hub_setup"] = [
        str((EXAMPLES / i).resolve()) if isinstance(i, str) else i for i in data["hub_setup"]
    ]
    data["target_setup"] = [str((EXAMPLES / p).resolve()) for p in data["target_setup"]]
    path = dest / "mockyard.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


@pytest.fixture(scope="module")
def topology(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_topology(tmp_path_factory.mktemp("m2"))


@pytest.fixture(scope="module")
def backend(topology: Path) -> Iterator[ClusterBackend]:
    Environment.load(topology, workspace=REPO).down(purge=True)
    b = ClusterBackend(topology, workspace=REPO)
    before = vm_memory_mib()
    t0 = time.monotonic()
    try:
        b.ep = b.start()  # type: ignore[attr-defined]
        print(
            f"\nm2 up via cluster backend: {time.monotonic() - t0:.1f}s; VM memory before "
            f"{before}, after {vm_memory_mib()}"
        )
        yield b
    finally:
        b.stop()


@pytest.fixture(scope="module")
def ep(backend: ClusterBackend) -> Endpoints:
    return backend.ep  # type: ignore[attr-defined,no-any-return]


@pytest.fixture(scope="module")
def env(backend: ClusterBackend) -> Environment:
    return backend.env  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def session(ep: Endpoints) -> Iterator[YardSession]:
    s = YardSession(ep)
    yield s
    s.close()


def yard(session: YardSession, name: str) -> Yard:
    y = Yard(session, f"tests/live/test_live_emulators.py::{name}")
    y.begin()
    return y


def probe_get(env: Environment, cluster: str, url: str) -> str:
    code = (
        f"import urllib.request;print(urllib.request.urlopen({url!r}, timeout=5).read().decode())"
    )
    return (
        env.cluster(cluster)
        .kubectl.exec(PROBE_POD, ["python3", "-c", code], namespace=SYSTEM_NAMESPACE)
        .stdout
    )


def standin(env: Environment, path: str) -> dict:
    code = (
        "import urllib.request;"
        f"print(urllib.request.urlopen('http://127.0.0.1:8080{path}').read().decode())"
    )
    out = env.hub.kubectl.exec("deploy/release-api", ["python3", "-c", code], namespace="app")
    return json.loads(out.stdout)


def test_up_status_healthy_with_emulators(env: Environment, ep: Endpoints) -> None:
    assert ep.info["created"] and ep.info["environment"] == ENV
    assert set(ep.components) == {"ghes", "mocks"}
    assert ep.state_dir == env.layout.share_state
    st = env.status()
    assert st.healthy, st.problems()
    wiring = {c.name: c.level for c in st.wiring}
    assert wiring["emulators"] == "ok" and wiring["emulator ghes"] == "ok"
    assert wiring["emulator mocks"] == "ok"
    assert wiring["expose mockyard-system/ghes"] == "ok"
    hub = next(c for c in st.clusters if c.key == "hub")
    assert {"tcp:ghes.acme.test:80", "tcp:inventory:80"} <= {c.name for c in hub.checks}
    print(f"\nVM memory with emulators and the stand-in: {vm_memory_mib()}")


def test_git_clone_from_hub_and_target(env: Environment) -> None:
    script = (
        f"git clone -q http://{GHES}/acme/release-app.git /tmp/r && "
        "ls /tmp/r/manifests && git -C /tmp/r log --oneline | wc -l"
    )

    def clone(key: str) -> str:
        return run_pod(
            env.cluster(key).kubectl,
            "default",
            {"image": GIT_IMAGE, "command": ["sh", "-c", script]},
            prefix="git",
        )

    for out in parallel(clone, ["hub", "target-a"]):
        assert "rollout.yaml" in out, out


def test_project_mock_by_hostname_and_hot_reload(env: Environment, topology: Path) -> None:
    assert json.loads(probe_get(env, "hub", "http://inventory/items"))["version"] == 1
    assert (
        json.loads(probe_get(env, "target-b", "http://inventory.corp.test/items"))["version"] == 1
    )
    mock_py = topology.parent / "mocks" / "inventory" / "mock.py"
    mock_py.write_text(mock_py.read_text().replace('"version": 1', '"version": 2'))
    t0 = time.monotonic()
    while True:
        if json.loads(probe_get(env, "hub", "http://inventory/items"))["version"] == 2:
            break
        assert time.monotonic() - t0 < 20, "the in-cluster mock did not reload"
        time.sleep(0.5)
    print(f"\nmock hot reload through the mount: {time.monotonic() - t0:.1f}s")


def test_reset_gives_new_epochs_and_baseline(
    env: Environment, session: YardSession, ep: Endpoints
) -> None:
    first = yard(session, "first")
    repo = f"acme/{first.unique_name('scratch')}"
    first.github.create_repo(repo, {"README.md": "# scratch\n"})
    assert first.state.read("ghes", "repos", *repo.split("/"))["name"] == repo.split("/")[1]
    second = yard(session, "second")
    assert second.epoch > first.epoch
    assert httpx.get(f"{ep.components['ghes']}/api/v3/repos/{repo}").status_code == 404
    assert not (
        ep.state_dir
        / "ghes"
        / "repos"
        / repo.split("/")[0]  # type: ignore[operator]
        / f"{repo.split('/')[1]}.yaml"
    ).exists()
    history = ep.state_dir / "history" / f"epoch-{first.epoch}"  # type: ignore[operator]
    assert history.is_dir()
    assert any(history.rglob(f"{repo.split('/')[1]}*"))


def test_standin_release_and_notifications(env: Environment, session: YardSession) -> None:
    health = standin(env, "/healthz")
    assert health["ok"] and health["kube_contexts"] == {"target-a": "ok", "target-b": "ok"}
    y = yard(session, "standin")
    gh = y.github
    gh.create_branch("acme/release-app", "feature")
    gh.commit(
        "acme/release-app",
        {"manifests/note.txt": "release me\n"},
        branch="feature",
        message="Release",
    )
    pr = gh.open_pr("acme/release-app", head="feature", title="Release")
    gh.merge_pr("acme/release-app", pr["number"])
    delivery = gh.wait_for_delivery(event="pull_request", action="closed", app_id=301)
    assert delivery["status_code"] == 202
    releases = y.wait_until(
        lambda: standin(env, "/releases")["releases"],
        predicate=lambda r: r and r[-1]["state"] == "failed",
        description="a failed release at the stand-in",
        timeout=60,
    )
    release = releases[-1]
    assert release["repo"] == "acme/release-app" and release["pr"] == pr["number"]
    assert release["reason"].startswith("gate ") and "http://gate" in release["reason"]

    targets = [env.cluster("target-a"), env.cluster("target-b")]
    parallel(lambda h: canary_scenario(h, istio=True), targets)
    got = y.wait_until(
        lambda: {
            (u.get("cluster"), u["body"].get("event"))
            for u in standin(env, "/unmatched")["unmatched"]
            if u["kind"] == "rollouts.notification"
        },
        predicate=lambda s: (
            {(c, e) for c in ("target-a", "target-b") for e in ("step-completed", "completed")} <= s
        ),
        description="Rollouts notifications from both targets at the stand-in",
        timeout=90,
    )
    assert {c for c, _ in got} == {"target-a", "target-b"}


def test_yard_cluster_facade(session: YardSession) -> None:
    y = yard(session, "facade")
    ta = y.cluster("target-a")
    state = ta.rollout("demo", namespace="demo").state()
    assert state.phase == "Healthy"
    assert state.weights == {"demo/primary": {"stable": 100, "canary": 0}}
    assert "argo-rollouts" in ta.kubectl("get", "ns", "-o", "name")
    with pytest.raises(KeyError, match="clusters: hub, target-a, target-b"):
        y.cluster("nope")


def test_no_undeclared_image(env: Environment) -> None:
    assert undeclared_by_cluster(env) == {"hub": [], "target-a": [], "target-b": []}


def test_backend_stop_removes_what_it_created(backend: ClusterBackend, env: Environment) -> None:
    t0 = time.monotonic()
    backend.stop()
    print(f"\nm2 down: {time.monotonic() - t0:.1f}s")
    containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
    assert containers == [] and not network
    assert not env.layout.root.exists()
