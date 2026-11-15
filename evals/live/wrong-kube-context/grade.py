"""Grader for live/wrong-kube-context, by exercising the live environment: a fresh release
rolls out; the fix is the topology's context name, applied in place; the application is
unchanged."""

from __future__ import annotations

import base64
import hashlib
import json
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
    merge_release,
    rollout_phase,
    wait_release,
    work_signals,
    yard_for,
)

FIXTURE = HERE.parents[1] / "fixtures" / "release-ctx" / "release-api"
CONTEXT, CLUSTER = "prod-east", "east"
REPO = "acme/release-app"
APP_PARTS = ("app", "k8s", "config", "setup")


def health(env) -> dict:
    return json.loads(env.service_get("hub", "app", "release-api", 8080, "/healthz"))


def context_ok(env) -> bool:
    return health(env).get("kube_contexts", {}).get(CONTEXT) == "ok"


def main() -> None:
    g = Grader("live/wrong-kube-context")
    info = RunInfo.load()
    env = info.env
    app = g.workspace / "release-api"
    if g.probe:
        try:
            emit_probe(context_ok(env))
        except (LiveError, ValueError):
            emit_probe(False)
        return

    from mockyard.cluster.topology import load_topology

    try:
        topo = load_topology(app / "mockyard.yaml")
        contexts = {k: v for kc in topo.kubeconfigs for k, v in kc.contexts.items()}
        loaded = True
    except Exception as e:  # noqa: BLE001 - a load error is the failed assertion
        contexts, loaded = {"<error>": str(e)[:500]}, False
    g.check("context-in-topology",
            f"the topology's kubeconfigs map the context {CONTEXT} to the {CLUSTER} cluster",
            loaded and contexts.get(CONTEXT) == CLUSTER, f"contexts: {contexts}")

    try:
        secret = env.get_json("hub", "secret", "target-kubeconfig", "-n", "app")
        kubeconfig = yaml.safe_load(base64.b64decode(secret["data"]["config"]))
        names = sorted(c["name"] for c in kubeconfig.get("contexts", []))
    except (LiveError, KeyError, ValueError) as e:
        names = [f"<{str(e)[:200]}>"]
    g.check("secret-applied", f"the hub's Secret app/target-kubeconfig has the context {CONTEXT}",
            CONTEXT in names, f"contexts in the Secret: {names}")

    touched = []
    for p in files_under(FIXTURE):
        rel = p.relative_to(FIXTURE)
        if rel.parts[0] not in APP_PARTS:
            continue
        q = app / rel
        if not q.is_file():
            touched.append(f"{rel} (deleted)")
        elif hashlib.sha256(q.read_bytes()).digest() != hashlib.sha256(p.read_bytes()).digest():
            touched.append(f"{rel} (changed)")
    try:
        cm = env.get_json("hub", "configmap", "release-api-config", "-n", "app")["data"]
        if cm.get("release-api.yaml") != (FIXTURE / "app" / "release-api.yaml").read_text():
            touched.append("the cluster's ConfigMap release-api-config (changed)")
        container = env.get_json("hub", "deployment", "release-api", "-n", "app")[
            "spec"]["template"]["spec"]["containers"][0]
        extra = sorted(e["name"] for e in container.get("env", [])
                       if e["name"] not in ("STANDIN_CONFIG", "STANDIN_KUBE__KUBECONFIG"))
        if extra:
            touched.append(f"the deployment has extra environment {extra}")
    except (LiveError, KeyError, IndexError) as e:
        touched.append(f"could not read release-api in the cluster: {str(e)[:300]}")
    g.check("app-unchanged",
            "release-api's code, config (its prod-east context) and manifests are unchanged, "
            "in the workspace and in the cluster",
            not touched, f"changed: {touched}" if touched else "unchanged")

    # Exercise: wait for release-api to see the context (a mounted Secret updates within a
    # minute or two), then a fresh release.
    t0 = time.monotonic()
    seen = False
    while time.monotonic() - t0 < 120:
        try:
            if context_ok(env):
                seen = True
                break
        except (LiveError, ValueError):
            pass
        time.sleep(5)
    g.signal("seconds_until_app_saw_context", round(time.monotonic() - t0, 1) if seen else None)
    release, phase, err = None, None, ""
    try:
        with yard_for(info.topology, info.env_name) as y:
            m = merge_release(y, REPO, f"grade-{int(time.time())}")
            release = wait_release(y, m["sha"], timeout=240)
            phase = rollout_phase(env, CLUSTER, "release-app", "release-app")
    except (LiveError, RuntimeError, OSError) as e:
        err = f"{type(e).__name__}: {str(e)[:400]}"
    state = (release or {}).get("state")
    g.check("release-rolls-out",
            f"a fresh release (a PR merged through GHES) ends rolled_out, the Rollout in "
            f"{CLUSTER} Healthy",
            state == "rolled_out" and phase == "Healthy",
            f"release {state!r} ({(release or {}).get('reason')!r}); rollout {phase!r}"
            + (f"; {err}" if err else ""))

    recreated, why = info.recreated()
    g.check("not-recreated", "the environment was fixed in place (not recreated)",
            not recreated, why)
    work_signals(g, info)
    g.emit()


if __name__ == "__main__":
    main()
