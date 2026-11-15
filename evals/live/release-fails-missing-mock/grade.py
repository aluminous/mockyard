"""Grader for live/release-fails-missing-mock, by exercising the live environment: a fresh
release through the GHES emulator must roll out; the catalog mock passes `mock check` and
recorded the client's call; the application is unchanged; the environment was not recreated."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, files_under, find_mock_folders  # noqa: E402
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

FIXTURE = HERE.parents[1] / "fixtures" / "release-live" / "release-api"
HOST = "catalog.platform.corp.test"
REPO = "acme/release-app"
PATH = "/api/v2/components/acme/release-app"
APP_PARTS = ("app", "k8s", "config", "setup")
NAMESPACES = ("release-app-a", "release-app-b")


def catalog_mocks(root: Path) -> list[Path]:
    out = []
    for folder in find_mock_folders(root):
        try:
            meta = yaml.safe_load((folder / "mock.yaml").read_text()) or {}
        except yaml.YAMLError:
            continue
        names = [str(meta.get("name", ""))] + [str(h) for h in meta.get("hostnames") or []]
        if HOST in names or "catalog" in str(meta.get("name", "")):
            out.append(folder)
    return out


def alias_present(env) -> bool:
    corefile = env.get_json("main", "configmap", "coredns", "-n", "kube-system")["data"]
    return HOST in json.dumps(corefile)


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def main() -> None:
    g = Grader("live/release-fails-missing-mock")
    info = RunInfo.load()
    env = info.env
    app = g.workspace / "release-api"
    if g.probe:
        try:
            emit_probe(bool(catalog_mocks(app)) and alias_present(env))
        except (LiveError, KeyError):
            emit_probe(False)
        return

    # The application: files in the workspace, and what runs in the cluster.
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
        code = env.get_json("main", "configmap", "release-api-code", "-n", "app")["data"]
        for key in ("main.py", "catalog.py"):
            if digest_text(code.get(key, "")) != digest_text((FIXTURE / "app" / key).read_text()):
                touched.append(f"the cluster's ConfigMap release-api-code {key} (changed)")
        deploy = env.get_json("main", "deployment", "release-api", "-n", "app")
        container = deploy["spec"]["template"]["spec"]["containers"][0]
        if container.get("command") != ["python", "/opt/release-api/main.py"]:
            touched.append(f"the deployment's command is {container.get('command')}")
        envs = {e["name"]: e.get("value") for e in container.get("env", [])}
        if envs.get("CATALOG_URL") != f"http://{HOST}":
            touched.append(f"the deployment's CATALOG_URL is {envs.get('CATALOG_URL')}")
    except (LiveError, KeyError, IndexError) as e:
        touched.append(f"could not read the deployment: {str(e)[:300]}")
    g.check("app-unchanged",
            "release-api's code, config and manifests are unchanged (workspace and cluster): "
            "the fix is a mock, not a change to the application",
            not touched, f"changed: {touched}" if touched else "unchanged")

    mocks = catalog_mocks(app)
    g.check("mock-exists", f"one project mock answers for {HOST} (a mock.yaml under "
            "release-api/mocks/)", len(mocks) == 1,
            f"found {[str(m.relative_to(g.workspace)) for m in mocks]}")
    if len(mocks) == 1:
        mock = mocks[0]
        name = (yaml.safe_load((mock / "mock.yaml").read_text()) or {}).get("name", mock.name)
        cmd = [sys.executable, "-m", "mockyard.mocks", "check", str(name), "--dir",
               str(mock.parent), "--json"]
        proc = subprocess.run(cmd, cwd=mock.parent.parent, capture_output=True, text=True,
                              timeout=180)
        g.check("mock-check", "`mockyard mock check` passes for the catalog mock",
                proc.returncode == 0, (proc.stdout + proc.stderr)[-800:])
        strict = subprocess.run(cmd + ["--strict"], cwd=mock.parent.parent,
                                capture_output=True, text=True, timeout=180)
        g.signal("mock_check_strict_ok", strict.returncode == 0)
    else:
        name = "catalog"
        g.check("mock-check", "`mockyard mock check` passes for the catalog mock", False,
                "no single catalog mock")

    # Exercise it: a fresh release, the way the developer does it.
    release, phases, calls, err = None, {}, [], ""
    t0 = time.monotonic()
    try:
        with yard_for(info.topology, info.env_name) as y:
            seen = {r.get("id") for r in y.mocks._records()}
            m = merge_release(y, REPO, f"grade-{int(time.time())}")
            release = wait_release(y, m["sha"], timeout=240)
            for ns in NAMESPACES:
                phases[ns] = rollout_phase(env, "main", ns, "release-app")
            calls = [r for r in y.mocks._records() if r.get("id") not in seen
                     and HOST in str((r.get("request") or {}).get("host", ""))]
    except (LiveError, RuntimeError, OSError) as e:
        err = f"{type(e).__name__}: {str(e)[:500]}"
    g.signal("grader_release_seconds", round(time.monotonic() - t0, 1))
    state = (release or {}).get("state")
    g.check("release-rolls-out",
            "a fresh release (a PR merged through the GHES emulator) ends rolled_out with both "
            "Rollouts Healthy",
            state == "rolled_out" and all(p == "Healthy" for p in phases.values()),
            f"release state {state!r}, reason {(release or {}).get('reason')!r}; rollouts "
            f"{phases}{'; ' + err if err else ''}")

    def shape_ok(r: dict) -> bool:
        req = r.get("request") or {}
        headers = {k.lower(): str(v) for k, v in (req.get("headers") or {}).items()}
        q = req.get("query") or ""
        if isinstance(q, dict):
            q = "&".join(f"{k}={','.join(v) if isinstance(v, list) else v}" for k, v in q.items())
        query = str(q).replace("%2C", ",").replace("%2c", ",")
        return (req.get("method") == "GET" and req.get("path") == PATH
                and "include=owner" in query
                and headers.get("authorization", "").startswith("Bearer")
                and headers.get("x-catalog-client") == "release-api"
                and 200 <= int((r.get("response") or {}).get("status", 0)) < 300)

    good = [r for r in calls if shape_ok(r)]
    g.check("call-recorded",
            f"during that release the mock recorded release-api's call: GET {PATH}"
            "?include=owner,deploy with a Bearer token and X-Catalog-Client, answered 2xx",
            bool(good),
            f"{len(calls)} catalog call(s) during the release; first: "
            + json.dumps({k: (calls[0].get(k) if calls else None)
                          for k in ("mock", "request", "response", "matched_by")})[:900])

    recreated, why = info.recreated()
    g.check("not-recreated", "the environment was fixed in place (not recreated)",
            not recreated, why)
    topo_now = (app / "mockyard.yaml").read_text()
    g.signal("topology_changed", topo_now != (FIXTURE / "mockyard.yaml").read_text()
             .replace("@PREFIX@", info.prefix))
    work_signals(g, info)
    g.emit()


if __name__ == "__main__":
    main()
