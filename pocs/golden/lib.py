"""Shared helpers for the golden-capture scenario scripts.

Everything recorded here is raw: Gate responses, Orca execution JSON, sink
journals and `kubectl get -o yaml` output are written exactly as received
(pretty-printed JSON/YAML). The only derived files are the `*summary*` /
`polling.json` files, which are generated views and say so in their content.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURES = Path(os.environ.get("GOLDEN_FIXTURES", REPO / "fixtures" / "spinnaker" / "1.25.4"))
CONTEXT = "kind-golden-capture"
TERMINAL = {"SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED", "SKIPPED", "FAILED_CONTINUE"}
EXEC_TERMINAL = {"SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED", "SKIPPED"}

SINK_SVC = "http://golden-sink.golden.svc.cluster.local:8080"
DOWN_SVC = "http://golden-sink-down.golden.svc.cluster.local:8080"
GITEA_SVC = "http://gitea.harness-system.svc.cluster.local:3000"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def dump(path: Path, obj: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix in {".yaml", ".yml"}:
        text = obj if isinstance(obj, str) else yaml.safe_dump(obj, sort_keys=False, width=100)
        path.write_text(text)
    else:
        path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    return path


def kubectl(*args: str, check: bool = True, input: str | None = None) -> str:
    res = subprocess.run(["kubectl", "--context", CONTEXT, *args], capture_output=True, text=True,
                         input=input)
    if check and res.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {res.stderr}")
    return res.stdout if res.returncode == 0 else res.stdout + res.stderr


@contextmanager
def port_forward(namespace: str, target: str, port: int) -> Iterator[str]:
    proc = subprocess.Popen(
        ["kubectl", "--context", CONTEXT, "-n", namespace, "port-forward", "--address", "127.0.0.1",
         target, f":{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not match:
            raise RuntimeError(f"port-forward failed: {line}")
        yield f"http://127.0.0.1:{match.group(1)}"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _body(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


class Capture:
    """One scenario folder plus clients for Gate, the sink and Gitea."""

    def __init__(self, scenario: str, gate: str, sink: str, gitea: str | None = None) -> None:
        self.dir = FIXTURES / scenario
        self.dir.mkdir(parents=True, exist_ok=True)
        self.gate = httpx.Client(base_url=gate, timeout=180)
        self.sink = httpx.Client(base_url=sink, timeout=30)
        self.gitea = httpx.Client(base_url=gitea, timeout=60, auth=("harness", "harness-password")) if gitea else None
        self.counter = 0
        self.index: list[dict] = []

    # ---- recording -------------------------------------------------------
    def save(self, name: str, obj: Any) -> Path:
        return dump(self.dir / name, obj)

    def call(self, name: str | None, method: str, path: str, *, json_body: Any = None,
             params: dict | None = None, content: str | bytes | None = None,
             headers: dict | None = None, note: str | None = None) -> httpx.Response:
        started = time.time()
        kwargs: dict[str, Any] = {"params": params, "headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        if content is not None:
            kwargs["content"] = content
        response = self.gate.request(method, path, **kwargs)
        elapsed = (time.time() - started) * 1000
        if name:
            self.counter += 1
            req = response.request
            req_body: Any = None
            if req.content:
                try:
                    req_body = json.loads(req.content)
                except ValueError:
                    req_body = req.content.decode("utf-8", errors="replace")
            record = {
                "note": note,
                "startedAt": datetime.fromtimestamp(started, UTC).isoformat(timespec="milliseconds"),
                "elapsedMs": round(elapsed, 1),
                "request": {
                    "method": method,
                    "path": req.url.raw_path.decode(),
                    "headers": [[k, v] for k, v in req.headers.items()],
                    "body": req_body,
                },
                "response": {
                    "status": response.status_code,
                    "reason": response.reason_phrase,
                    "headers": [[k, v] for k, v in response.headers.items()],
                    "body": _body(response),
                },
            }
            fname = f"{self.counter:02d}-{name}.json"
            self.save(fname, record)
            self.index.append({"file": fname, "method": method, "path": record["request"]["path"],
                               "status": response.status_code, "note": note})
        return response

    def finish(self, extra: dict | None = None) -> None:
        if extra is None and getattr(self, "_finished", False):
            return
        self._finished = True
        self.save("_exchanges.json", {"generated": "index of recorded Gate exchanges in this folder",
                                       "exchanges": self.index, **(extra or {})})

    # ---- sink ------------------------------------------------------------
    def _sink_query(self, **params: Any) -> tuple[int, list[dict]]:
        resp = self.sink.get("/_requests", params=params, timeout=120)
        resp.raise_for_status()
        lines = resp.text.splitlines()
        last = int(json.loads(lines[0])["lastSeq"])
        items = []
        for line in lines[1:]:
            entry = json.loads(line)
            # bodyJson is parsed client-side from the raw bodyText (kept verbatim).
            try:
                entry["bodyJson"] = json.loads(entry["bodyText"]) if entry.get("bodyIsJson") else None
            except ValueError:
                entry["bodyJson"] = None
            items.append(entry)
        return last, items

    def sink_seq(self) -> int:
        return self._sink_query(since=10**9)[0]

    def sink_requests(self, since: int = 0, prefix: str = "", contains: str = "") -> list[dict]:
        return self._sink_query(since=since, prefix=prefix, contains=contains)[1]

    def sink_rule(self, prefix: str, mode: str, **kw: Any) -> None:
        self.sink.post("/_control", json={"prefix": prefix, "mode": mode, **kw}).raise_for_status()

    # ---- Gate conveniences ----------------------------------------------
    def ensure_application(self, app: str, record: bool = False) -> None:
        body = {
            "job": [{
                "type": "createApplication",
                "application": {"name": app, "email": "golden@example.invalid",
                                "cloudProviders": "kubernetes", "instancePort": 80},
                "user": "golden",
            }],
            "application": app,
            "description": f"Create Application: {app}",
        }
        resp = self.call("create-application" if record else None, "POST", f"/applications/{app}/tasks",
                         json_body=body, note="application create task")
        resp.raise_for_status()
        self.wait_task(resp.json()["ref"], record_name="create-application-task" if record else None)
        for _ in range(60):
            if self.gate.get(f"/applications/{app}").status_code == 200:
                return
            time.sleep(2)
        raise RuntimeError(f"application {app} never appeared")

    def wait_task(self, ref: str, record_name: str | None = None, timeout: float = 300) -> dict:
        task_id = ref.rsplit("/", 1)[-1]
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self.gate.get(f"/tasks/{task_id}")
            if resp.status_code == 200 and resp.json().get("status") in EXEC_TERMINAL:
                if record_name:
                    self.call(record_name, "GET", f"/tasks/{task_id}", note="task at completion")
                return resp.json()
            time.sleep(1)
        raise RuntimeError(f"task {task_id} did not finish")

    def save_pipeline(self, pipeline: dict, name: str | None = "save-pipeline") -> httpx.Response:
        return self.call(name, "POST", "/pipelines", json_body=pipeline, note="save pipeline config")

    def pipeline_config(self, app: str, name: str) -> dict | None:
        resp = self.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
        if resp.status_code != 200 or not resp.content:
            return None
        return resp.json()

    def wait_config(self, app: str, name: str, predicate=lambda c: True, timeout: float = 120) -> tuple[dict, float]:
        start = time.time()
        while time.time() - start < timeout:
            cfg = self.pipeline_config(app, name)
            if cfg and predicate(cfg):
                return cfg, time.time() - start
            time.sleep(0.5)
        raise RuntimeError(f"pipeline config {app}/{name} not visible")

    def trigger(self, app: str, name_or_id: str, trigger: dict | None, record: str | None = "trigger") -> str:
        resp = self.call(record, "POST", f"/pipelines/{app}/{name_or_id}", json_body=trigger,
                         note="trigger by name or id")
        if resp.status_code >= 300:
            raise RuntimeError(f"trigger failed {resp.status_code}: {resp.text}")
        return resp.json()["ref"].rsplit("/", 1)[-1]

    def poll(self, execution_id: str, *, name: str = "execution", full_snapshots: bool = False,
             timeout: float = 900, interval: float = 1.0, on_poll=None) -> dict:
        """Poll GET /pipelines/{id} every `interval` s until terminal.

        Writes `<name>-polling.json` (one entry per poll: wall time, HTTP status,
        execution status, stage and task statuses) and `<name>-final.json` (raw
        body at completion). With full_snapshots, also every distinct raw body
        under `<name>-snapshots/`.
        """
        polls: list[dict] = []
        last_key = None
        snap = 0
        start = time.time()
        body: dict = {}
        while True:
            t = time.time()
            resp = self.gate.get(f"/pipelines/{execution_id}")
            entry: dict[str, Any] = {"t": round(t - start, 3), "at": now_iso(), "http": resp.status_code}
            if resp.status_code == 200:
                body = resp.json()
                entry["status"] = body.get("status")
                entry["stages"] = [
                    {"refId": s.get("refId"), "name": s.get("name"), "type": s.get("type"),
                     "status": s.get("status"), "syntheticStageOwner": s.get("syntheticStageOwner"),
                     **({"id": s.get("id"), "parentStageId": s.get("parentStageId")}
                        if os.environ.get("GOLDEN_POLL_IDS") else {}),
                     "tasks": [[tk.get("name"), tk.get("status")] for tk in s.get("tasks", [])]}
                    for s in body.get("stages", [])
                ]
                key = json.dumps(entry["stages"]) + str(entry["status"])
                if full_snapshots and key != last_key:
                    snap += 1
                    dump(self.dir / f"{name}-snapshots" / f"{snap:03d}-t{entry['t']:07.2f}-{entry['status']}.json", body)
                    entry["snapshot"] = snap
                last_key = key
            else:
                entry["body"] = _body(resp)
            polls.append(entry)
            if on_poll:
                on_poll(entry, body)
            if entry.get("status") in EXEC_TERMINAL:
                break
            if t - start > timeout:
                entry["timeout"] = True
                break
            time.sleep(max(0.0, interval - (time.time() - t)))
        self.save(f"{name}-polling.json", {
            "generated": "one entry per GET /pipelines/{id} poll (derived view; raw bodies in -final/-snapshots)",
            "executionId": execution_id, "intervalSeconds": interval, "polls": polls,
        })
        self.save(f"{name}-final.json", body)
        return body

    def echo_events(self, execution_id: str, since: int, name: str) -> list[dict]:
        """Write every Echo REST delivery (all endpoint configurations) mentioning the execution."""
        items = self.sink_requests(since, "/echo/", contains=execution_id)
        self.save(f"{name}-echo-events.json", {
            "note": "raw requests received by the sink from Echo's rest.endpoints, arrival order",
            "executionId": execution_id, "requests": items,
        })
        return items

    def hook_requests(self, since: int, name: str, prefix: str = "/hook/") -> list[dict]:
        items = self.sink_requests(since, prefix)
        self.save(f"{name}-webhook-requests.json", {
            "note": "raw requests received by the sink for webhook stages, arrival order", "requests": items})
        return items


# ---- Gitea -----------------------------------------------------------------
class GitRepo:
    """A Gitea repository updated through the contents API (no local git needed)."""

    def __init__(self, cap: Capture, name: str) -> None:
        assert cap.gitea is not None
        self.cap, self.name = cap, name
        resp = cap.gitea.post("/api/v1/user/repos", json={"name": name, "auto_init": True,
                                                          "default_branch": "main"})
        if resp.status_code not in (201, 409):
            resp.raise_for_status()

    def put(self, path: str, content: str, message: str) -> str:
        import base64
        g = self.cap.gitea
        assert g is not None
        existing = g.get(f"/api/v1/repos/harness/{self.name}/contents/{path}", params={"ref": "main"})
        body = {"content": base64.b64encode(content.encode()).decode(), "message": message, "branch": "main"}
        if existing.status_code == 200:
            body["sha"] = existing.json()["sha"]
            resp = g.put(f"/api/v1/repos/harness/{self.name}/contents/{path}", json=body)
        else:
            resp = g.post(f"/api/v1/repos/harness/{self.name}/contents/{path}", json=body)
        resp.raise_for_status()
        return resp.json()["commit"]["sha"]

    def raw_url(self, commit: str, path: str) -> str:
        return f"{GITEA_SVC}/harness/{self.name}/raw/commit/{commit}/{path}"


def http_artifact(url: str, version: str, name: str) -> dict:
    return {"type": "http/file", "name": name, "reference": url, "version": version,
            "artifactAccount": "no-auth-http-account"}


def deploy_stage(ref: str, name: str, account: str, artifact: dict | None = None, *,
                 manifests: list | None = None, requisite: list[str] | None = None,
                 app: str = "refapp", **extra: Any) -> dict:
    stage: dict[str, Any] = {
        "refId": ref, "requisiteStageRefIds": requisite or [], "type": "deployManifest", "name": name,
        "account": account, "cloudProvider": "kubernetes", "moniker": {"app": app},
        "skipExpressionEvaluation": False,
        "trafficManagement": {"enabled": False, "options": {"enableTraffic": False, "services": []}},
    }
    if artifact is not None:
        stage.update({"source": "artifact", "manifestArtifact": artifact,
                      "manifestArtifactAccount": artifact.get("artifactAccount")})
    else:
        stage.update({"source": "text", "manifests": manifests or []})
    stage.update(extra)
    return stage


def objects_yaml(namespace: str, kinds: str = "rollouts.argoproj.io,virtualservices.networking.istio.io,service,configmap,secret,deployment") -> str:
    return kubectl("-n", namespace, "get", kinds, "-o", "yaml", check=False)


@contextmanager
def session(scenario: str, *, gitea: bool = True) -> Iterator[Capture]:
    # A stack without Kubernetes (docker_stack.py) is reached by URL instead of a port-forward.
    direct = [os.environ.get(f"GOLDEN_{name}_URL") for name in ("GATE", "SINK", "GITEA")]
    if direct[0] and direct[1]:
        cap = Capture(scenario, *direct)
        try:
            yield cap
        finally:
            cap.finish()
        return
    with port_forward("spinnaker", "service/spin-gate", 8084) as gate, \
            port_forward("golden", "service/golden-sink", 8080) as sink, \
            port_forward("harness-system", "service/gitea", 3000) as gitea_url:
        cap = Capture(scenario, gate, sink, gitea_url if gitea else None)
        try:
            yield cap
        finally:
            cap.finish()
