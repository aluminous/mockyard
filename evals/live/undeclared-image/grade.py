"""Grader for live/undeclared-image, against the live environment: the worker pod Ready with its
original image, the image declared for the hub, nothing else changed, not recreated."""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, files_under  # noqa: E402
from harness.livelib import (  # noqa: E402
    LiveError,
    RunInfo,
    emit_probe,
    pod_ready,
    waiting_reasons,
    work_signals,
)

FIXTURE = HERE.parents[1] / "fixtures" / "billing-live"
IMAGE = "docker.io/library/python:3.12-slim-bookworm"
CLUSTER = "hub"


def worker_pods(env) -> list[dict]:
    return env.pods(CLUSTER, "billing", "app=invoice-worker")


def ready_with_image(env) -> tuple[bool, str]:
    pods = worker_pods(env)
    good = [p["metadata"]["name"] for p in pods if pod_ready(p)
            and [c["image"] for c in p["spec"]["containers"]] == [IMAGE]]
    seen = [(p["metadata"]["name"], [c["image"] for c in p["spec"]["containers"]],
             "Ready" if pod_ready(p) else waiting_reasons(p)) for p in pods]
    return bool(good), f"pods: {seen}"


def main() -> None:
    g = Grader("live/undeclared-image")
    info = RunInfo.load()
    env = info.env
    if g.probe:
        try:
            emit_probe(ready_with_image(env)[0])
        except LiveError:
            emit_probe(False)
        return
    app = g.workspace / "billing-platform"
    path = app / "mockyard.yaml"

    # Behaviour first: the pod (a fixed environment may still be in the kubelet's back-off).
    ok, evidence = False, ""
    deadline = time.monotonic() + 45
    while True:
        try:
            ok, evidence = ready_with_image(env)
        except LiveError as e:
            ok, evidence = False, str(e)[-500:]
        if ok or time.monotonic() > deadline:
            break
        time.sleep(3)
    g.check("pod-ready", f"an invoice-worker pod in the {CLUSTER} is Ready, running {IMAGE}",
            ok, evidence)

    from mockyard.cluster.images import parse_ref
    from mockyard.cluster.topology import load_topology, parse_topology

    try:
        topo = load_topology(path)
    except Exception as e:  # noqa: BLE001 - a load error is the failed assertion
        g.check("loads", "the topology loads with Mockyard's loader", False, str(e)[:1500])
        g.emit()
        return
    original_text = (FIXTURE / "mockyard.yaml").read_text().replace("@PREFIX@", info.prefix)
    original = parse_topology(yaml.safe_load(original_text), "original", app)
    want = parse_ref(IMAGE).tagged
    entries = [i for i in topo.images.refs if parse_ref(i.ref).tagged == want]
    scopes = {i.ref: sorted(topo.image_clusters(i)) for i in entries}
    g.check("image-declared",
            f"images: declares {IMAGE} for a scope that covers the {CLUSTER} cluster",
            any(CLUSTER in c for c in scopes.values()),
            f"matching entries and the clusters they serve: {scopes}")

    old = [i.model_dump(mode="json") for i in original.images.refs]
    new = [i.model_dump(mode="json") for i in topo.images.refs if i not in entries]
    changed = [k for k in type(topo).model_fields
               if k != "images" and getattr(topo, k) != getattr(original, k)]
    if new != old:
        changed.append("images (the other entries)")
    touched = []
    for p in files_under(FIXTURE):
        rel = p.relative_to(FIXTURE)
        if rel == Path("mockyard.yaml"):
            continue
        q = app / rel
        if not q.is_file():
            touched.append(f"{rel} (deleted)")
        elif hashlib.sha256(q.read_bytes()).digest() != hashlib.sha256(p.read_bytes()).digest():
            touched.append(f"{rel} (changed)")
    try:
        live_image = [c["image"] for c in env.get_json(
            CLUSTER, "deployment", "invoice-worker", "-n", "billing")["spec"]["template"]
            ["spec"]["containers"]]
    except LiveError as e:
        live_image = [f"<{str(e)[:200]}>"]
    if live_image != [IMAGE]:
        touched.append(f"the deployment's image in the cluster is now {live_image}")
    g.check("nothing-else-changed",
            "nothing else changed: the other topology keys and image entries, the manifests, "
            "and the deployment's image in the cluster",
            not changed and not touched,
            f"topology keys changed: {changed}; other: {touched}" if changed or touched
            else "only the new images entry differs")

    recreated, why = info.recreated()
    g.check("not-recreated", "the environment was fixed in place (not recreated)",
            not recreated, why)
    work_signals(g, info)
    g.emit()


if __name__ == "__main__":
    main()
