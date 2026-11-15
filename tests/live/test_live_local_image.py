"""Local images through the registry proxy, on a single-cluster modern and a single-cluster
legacy environment (`lim`, `lil`; clusters `my-lim-main`, `my-lil-main`), one at a time.

For each: build a tiny image with `podman build` (FROM `docker.io/library/alpine:3`, already
in the store; nothing is pulled), declare it under its own name and mapped to a
production-style name, deploy both with `imagePullPolicy: Always`, rebuild; `mockyard reload`
and a plain `kubectl rollout restart` both run the new build. A pod with an undeclared image
fails fast, `status` names the pod and the image (with the images hint, not the recreate
one), and the violation clears once the pod is deleted. The images built here carry the label
`mockyard-live=local-image` and are removed at the end.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from live_support import REPO, leftovers

from mockyard.cli.app import main as cli
from mockyard.cluster import Environment, Kubectl
from mockyard.core.readiness import wait_until

pytestmark = [pytest.mark.live, pytest.mark.timeout(1500)]

LABEL = "mockyard-live=local-image"
LOCAL = "localhost/mockyard-live-app:dev"
PROD = "registry.corp.example/team/app:1.2.3"
UNDECLARED = "docker.io/library/nginx:1.27"
NUMBERS: dict[str, Any] = {}


def topology(name: str, profile: str) -> str:
    return yaml.safe_dump({
        "schema": 1, "name": name,
        "clusters": {"main": {"profile": profile, "roles": ["hub", "target"],
                              "components": []}},
        "images": [{"ref": LOCAL, "local": True}, {"ref": PROD, "local": LOCAL}],
    }, sort_keys=False)


def build(version: str) -> float:
    ctx = REPO / ".mockyard" / "live-local-image-ctx"
    shutil.rmtree(ctx, ignore_errors=True)
    ctx.mkdir(parents=True)
    (ctx / "version").write_text(version + "\n")
    (ctx / "Dockerfile").write_text(
        f"FROM docker.io/library/alpine:3\nLABEL {LABEL}\nCOPY version /version\n"
        'CMD ["sh", "-c", "cat /version; exec sleep 3600"]\n')
    t = time.monotonic()
    subprocess.run(["podman", "build", "--pull=never", "-q", "-t", LOCAL, str(ctx)], check=True,
                   capture_output=True, text=True, timeout=300)
    shutil.rmtree(ctx, ignore_errors=True)
    return time.monotonic() - t


def remove_built_images() -> None:
    ids = subprocess.run(["podman", "images", "-q", "--filter", f"label={LABEL}"],
                         capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["podman", "rmi", "-f", *sorted(set(ids))], capture_output=True)


def deployment(name: str, image: str, policy: str = "Always") -> dict[str, Any]:
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": "default"},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}},
                                  "spec": {"terminationGracePeriodSeconds": 0,
                                           "containers": [{"name": "app", "image": image,
                                                           "imagePullPolicy": policy}]}}}}


def running_version(k: Kubectl, name: str) -> str:
    def one() -> str | None:
        pods = k.get_json("pods", "-l", f"app={name}", namespace="default")["items"]
        live = [p["metadata"]["name"] for p in pods if not p["metadata"].get("deletionTimestamp")
                and p["status"].get("phase") == "Running"]
        return live[0] if len(live) == 1 else None

    pod = wait_until(one, timeout=120, interval=0.5, what=f"one running pod of {name}")
    return k.run("exec", pod, "-n", "default", "--", "cat", "/version").stdout.strip()


@pytest.fixture(scope="module", params=["modern", "legacy"])
def env(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
        ) -> Iterator[Environment]:
    profile = request.param
    name = {"modern": "lim", "legacy": "lil"}[profile]
    folder = tmp_path_factory.mktemp(name)
    topo = folder / "mockyard.yaml"
    topo.write_text(topology(name, profile))
    build("v1")
    e = Environment.load(topo, workspace=REPO)
    e.down(purge=True)
    try:
        t = time.monotonic()
        result = e.up()
        NUMBERS[f"{profile} up_s"] = round(time.monotonic() - t, 1)
        assert result.created
        e.hub.kubectl.apply([deployment("app", LOCAL), deployment("prod", PROD)])
        for d in ("app", "prod"):
            e.hub.kubectl.rollout_status(f"deployment/{d}", namespace="default", timeout=180)
        yield e
    finally:
        e.down(purge=True)
        containers, network = leftovers(f"my-{name}-", f"mockyard-{name}")
        remove_built_images()
        print(f"\nlocal-image numbers: {json.dumps(NUMBERS)}")
        assert containers == [] and not network


def test_deployed_local_images_run_the_first_build(env: Environment) -> None:
    k = env.hub.kubectl
    assert running_version(k, "app") == "v1"
    assert running_version(k, "prod") == "v1"  # the production name, mapped to the local one
    st = env.status()
    assert st.healthy, st.problems()
    checks = {c.name: c for c in st.clusters[0].checks}
    assert checks["registry"].level == "ok" and checks["images"].level == "ok"


def test_reload_runs_the_new_build(env: Environment, capsys: pytest.CaptureFixture[str]) -> None:
    k = env.hub.kubectl
    profile = env.profiles["main"].name
    t = time.monotonic()
    build("v2")
    res = env.reload("app")
    NUMBERS[f"{profile} rebuild+reload_s"] = round(time.monotonic() - t, 2)
    NUMBERS[f"{profile} reload_s"] = res["seconds"]
    assert res["action"] == "set image" and res["changed"][0].startswith(
        "app=localhost/mockyard-live-app@sha256:")
    assert running_version(k, "app") == "v2"
    # unchanged image: a restart, through the CLI
    src = env.topology.source
    assert src is not None
    code = cli(["reload", "app", "-f", str(src), "--workspace", str(REPO)])
    out = capsys.readouterr().out
    assert code == 0 and "unchanged image; restarted" in out, out
    assert running_version(k, "app") == "v2"
    # the production-name deployment, by reload too
    res = env.reload("deployment/prod")
    assert res["changed"][0].startswith("app=registry.corp.example/team/app@sha256:")
    assert running_version(k, "prod") == "v2"


def test_plain_rollout_restart_with_always_runs_the_new_build(env: Environment) -> None:
    k = env.hub.kubectl
    profile = env.profiles["main"].name
    # `prod` is pinned to a digest by the reload above: put the tag back (as a manifest would)
    k.apply(deployment("prod", PROD))
    k.rollout_status("deployment/prod", namespace="default", timeout=120)
    t = time.monotonic()
    build("v3")
    k.run("rollout", "restart", "deployment/prod", "-n", "default")
    k.rollout_status("deployment/prod", namespace="default", timeout=120)
    NUMBERS[f"{profile} rebuild+rollout-restart_s"] = round(time.monotonic() - t, 2)
    assert running_version(k, "prod") == "v3"


def test_undeclared_image_fails_fast_and_clears(env: Environment) -> None:
    k = env.hub.kubectl
    profile = env.profiles["main"].name
    t = time.monotonic()
    k.apply(deployment("undeclared", UNDECLARED, "IfNotPresent"))

    def failing() -> str | None:
        pods = k.get_json("pods", "-l", "app=undeclared", namespace="default")["items"]
        st = [cs for p in pods for cs in p["status"].get("containerStatuses", [])]
        reason = st[0]["state"].get("waiting", {}).get("reason", "") if st else ""
        return reason if reason in ("ErrImagePull", "ImagePullBackOff") else None

    wait_until(failing, timeout=60, interval=0.25, what="ErrImagePull")
    NUMBERS[f"{profile} undeclared_fail_s"] = round(time.monotonic() - t, 2)
    pod = k.get_json("pods", "-l", "app=undeclared", namespace="default")["items"][0]
    pod_name = f"default/{pod['metadata']['name']}"

    def reported() -> Any:
        st = env.status()
        checks = {c.name: c for c in st.clusters[0].checks}
        return st if checks["images"].level == "fail" else None

    st = wait_until(reported, timeout=60, interval=2, what="images check fails")
    detail = {c.name: c for c in st.clusters[0].checks}["images"].detail
    assert f"pod {pod_name} asked for image {UNDECLARED}, which is not declared: add it under " \
        "images: in mockyard.yaml" in detail, detail
    assert not st.healthy and st.hint is not None
    assert "node IPs changed" not in st.hint and "images:" in st.hint
    assert [v.pod for v in env.hub.undeclared_images()] == [pod_name]
    k.run("delete", "deployment", "undeclared", "-n", "default", "--wait=true")
    wait_until(lambda: not k.get_json("pods", "-l", "app=undeclared",
                                      namespace="default")["items"] or None,
               timeout=60, interval=1, what="undeclared pod gone")
    st = env.status()
    assert st.healthy, st.problems()


def test_proxy_made_no_network_connection(env: Environment) -> None:
    recs = [json.loads(line) for line in Path(env.layout.registry_log).read_text().splitlines()]
    assert not [r for r in recs if r.get("event") == "outbound-connect"]
    assert any(r.get("event") == "local-export" for r in recs)
