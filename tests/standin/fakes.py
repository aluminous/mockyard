"""Fake Gate and fake Kubernetes API for the stand-in tests.

The fake Gate answers with the bodies recorded from real Spinnaker 1.25.4
(``data/gate-shapes.json``, see ``make_shapes.py``): ids and names are substituted, nothing
else is invented, except where marked ``assumed``. It keeps a request log, makes a saved
pipeline readable only after a delay (or after N reads), as real Gate does, and stores
executions the tests then drive (``SpinnakerDriver``).
"""

from __future__ import annotations

import copy
import itertools
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

SHAPES = json.loads((Path(__file__).parent / "data" / "gate-shapes.json").read_text())
RECORDED = SHAPES["responses"]
_ULID = itertools.count(1)


def ulid() -> str:
    return f"01MOCK{next(_ULID):020d}"


def recorded(name: str) -> tuple[int, Any]:
    entry = RECORDED[name]
    return entry["status"], copy.deepcopy(entry["body"])


def _json(status: int, body: Any) -> Response:
    if body is None:
        return Response(status_code=status)
    return JSONResponse(body, status_code=status)


def _subst(body: Any, old: str, new: str) -> Any:
    return json.loads(json.dumps(body).replace(old, new))


@dataclass
class Execution:
    id: str
    application: str
    name: str
    parameters: dict[str, Any]
    config: dict[str, Any]
    status: str = "RUNNING"
    stage_status: dict[str, str] = field(default_factory=dict)


class FakeGate:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.apps: set[str] = set()
            self.tasks: dict[str, dict[str, Any]] = {}
            self.templates: dict[str, dict[str, Any]] = {}
            self.configs: dict[tuple[str, str], dict[str, Any]] = {}
            self.visible_at: dict[tuple[str, str], float] = {}
            self.hidden_reads: dict[tuple[str, str], int] = {}
            self.executions: dict[str, Execution] = {}
            self.requests: list[tuple[str, str, Any]] = []
            self.visibility_delay = 0.03
            self.hide_reads = 0
            """Reads of a just-saved config that still answer "not found" (on top of the
            delay)."""

    # ------------------------------------------------------------------ helpers

    def calls(self, method: str | None = None, prefix: str = "") -> list[tuple[str, str, Any]]:
        with self.lock:
            return [r for r in self.requests
                    if (method is None or r[0] == method) and r[1].startswith(prefix)]

    def config(self, app: str, name: str) -> dict[str, Any] | None:
        with self.lock:
            return copy.deepcopy(self.configs.get((app, name)))

    def execution_list(self) -> list[Execution]:
        with self.lock:
            return list(self.executions.values())

    def set_execution(self, execution_id: str, status: str) -> None:
        with self.lock:
            self.executions[execution_id].status = status

    # --------------------------------------------------------------------- routes

    def app(self) -> Starlette:
        async def log(request: Request) -> Any:
            raw = await request.body()
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw.decode(errors="replace")
            path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            with self.lock:
                self.requests.append((request.method, path, body))
            return body

        async def application(request: Request) -> Response:
            await log(request)
            app = request.path_params["app"]
            with self.lock:
                exists = app in self.apps
            if not exists:
                status, body = recorded("application_unknown")
                body["message"] = f"Application not found (id: {app})"
                return _json(status, body)
            status, body = recorded("application_get")
            body = _subst(body, '"refapp"', json.dumps(app))
            return _json(status, body)

        async def app_task(request: Request) -> Response:
            payload = await log(request)
            app = request.path_params["app"]
            status, body = recorded("application_create")
            task_id = ulid()
            body["ref"] = f"/tasks/{task_id}"
            _, task = recorded("application_task")
            recorded_id = task["id"]
            task = _subst(task, recorded_id, task_id)
            task = _subst(task, '"refapp"', json.dumps(app))
            job = (payload or {}).get("job") or [{}]
            with self.lock:
                self.tasks[task_id] = task
                if job[0].get("type") == "createApplication":
                    self.apps.add(app)
            return _json(status, body)

        async def task(request: Request) -> Response:
            await log(request)
            with self.lock:
                found = self.tasks.get(request.path_params["tid"])
            if not found:
                return _json(404, {"status": 404, "error": "Not Found",
                                   "message": "assumed"})
            return _json(200, found)

        async def template_get(request: Request) -> Response:
            await log(request)
            tid = request.path_params["tid"]
            with self.lock:
                tpl = copy.deepcopy(self.templates.get(tid))
            if tpl is None:
                status, body = recorded("template_unknown")
                return _json(status, _subst(body, "no-such-template", tid))
            return _json(200, tpl)

        def _task_body(name: str, tid: str) -> tuple[int, Any]:
            status, body = recorded(name)
            return status, _subst(body, "golden-reference", tid)

        async def template_create(request: Request) -> Response:
            tpl = await log(request)
            tid = (tpl or {}).get("id")
            with self.lock:
                exists = tid in self.templates
                if not exists:
                    self.templates[tid] = copy.deepcopy(tpl)
            return _json(*_task_body("template_create_duplicate" if exists
                                     else "template_create", tid))

        async def template_update(request: Request) -> Response:
            tpl = await log(request)
            tid = request.path_params["tid"]
            with self.lock:
                self.templates[tid] = copy.deepcopy(tpl)
            return _json(*_task_body("template_update", tid))

        async def save(request: Request) -> Response:
            body = await log(request)
            if not isinstance(body, dict) or not body.get("name") or \
                    not body.get("application"):
                return _json(400, {"timestamp": 0, "status": 400, "error": "Bad Request",
                                   "message": "A pipeline requires name and application "
                                              "fields"})
            ref = ((body.get("template") or {}).get("reference") or "")
            tid = ref.removeprefix("spinnaker://")
            with self.lock:
                known = tid in self.templates
            if body.get("schema") == "v2" and not known:
                return _json(*recorded("save_unknown_template"))
            key = (body["application"], body["name"])
            _, shape = recorded("pipeline_config")
            stored = {**{k: shape[k] for k in ("lastModifiedBy", "index")}, **body,
                      "id": body.get("id") or str(uuid.uuid4()),
                      "updateTs": str(int(time.time() * 1000))}
            with self.lock:
                self.configs[key] = stored
                self.visible_at[key] = time.monotonic() + self.visibility_delay
                self.hidden_reads[key] = self.hide_reads
            status, empty = recorded("save_pipeline")
            return _json(status, empty)

        async def pipeline_config(request: Request) -> Response:
            await log(request)
            key = (request.path_params["app"], request.path_params["name"])
            with self.lock:
                cfg = copy.deepcopy(self.configs.get(key))
                visible = cfg is not None and time.monotonic() >= self.visible_at[key]
                if visible and self.hidden_reads.get(key, 0) > 0:
                    self.hidden_reads[key] -= 1
                    visible = False
            if not visible:
                # assumed: the capture never read a config before it existed
                return _json(404, {"timestamp": 0, "status": 404, "error": "Not Found",
                                   "message": "assumed: pipeline config not found"})
            return _json(200, cfg)

        async def trigger(request: Request) -> Response:
            body = await log(request)
            app, name = request.path_params["app"], request.path_params["name"]
            with self.lock:
                cfg = self.configs.get((app, name))
            if cfg is None:
                status, err = recorded("trigger_unknown_pipeline")
                err["message"] = f"Pipeline configuration not found (id: {name})"
                return _json(status, err)
            ex = Execution(ulid(), app, name, dict((body or {}).get("parameters") or {}),
                           copy.deepcopy(cfg))
            with self.lock:
                self.executions[ex.id] = ex
            status, ref = recorded("trigger")
            ref["ref"] = f"/pipelines/{ex.id}"
            return _json(status, ref)

        async def execution(request: Request) -> Response:
            await log(request)
            eid = request.path_params["eid"]
            with self.lock:
                ex = self.executions.get(eid)
            if ex is None:
                status, err = recorded("execution_unknown")
                err["message"] = f"Pipeline not found (id: {eid})"
                return _json(status, err)
            shape = copy.deepcopy(SHAPES["reference"]["execution_final"])
            shape.update(id=ex.id, application=ex.application, name=ex.name, status=ex.status)
            shape["trigger"]["parameters"] = ex.parameters
            for stage in shape["stages"]:
                stage["status"] = ex.stage_status.get(stage["refId"], ex.status)
            return _json(200, shape)

        return Starlette(routes=[
            Route("/applications/{app}", application, methods=["GET"]),
            Route("/applications/{app}/tasks", app_task, methods=["POST"]),
            Route("/tasks/{tid}", task, methods=["GET"]),
            Route("/v2/pipelineTemplates/create", template_create, methods=["POST"]),
            Route("/v2/pipelineTemplates/update/{tid}", template_update, methods=["POST"]),
            Route("/v2/pipelineTemplates/{tid}", template_get, methods=["GET"]),
            Route("/pipelines", save, methods=["POST"]),
            Route("/applications/{app}/pipelineConfigs/{name}", pipeline_config,
                  methods=["GET"]),
            Route("/pipelines/{app}/{name}", trigger, methods=["POST"]),
            Route("/pipelines/{eid}", execution, methods=["GET"]),
        ])


# --------------------------------------------------------------------- Kubernetes


def rollout(name: str, namespace: str, phase: str, *, step: int | None = 2,
            stable: str = "aaa111", canary: str = "aaa111", generation: int = 2,
            observed: int | None = None, abort: bool = False) -> dict[str, Any]:
    """An Argo Rollouts ``Rollout`` object as the API returns it (fields the stand-in reads)."""
    status: dict[str, Any] = {
        "phase": phase, "currentStepIndex": step, "stableRS": stable,
        "currentPodHash": canary,
        "observedGeneration": str(observed if observed is not None else generation),
    }
    if abort:
        status["abort"] = True
    return {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
        "metadata": {"name": name, "namespace": namespace, "generation": generation},
        "spec": {"strategy": {"canary": {"steps": [{"setWeight": 50},
                                                   {"pause": {"duration": "10s"}}]}}},
        "status": status,
    }


class FakeKube:
    """One server, one path prefix per cluster: ``{base}/{cluster}/apis/...``. Each cluster
    expects its own bearer token."""

    def __init__(self, clusters: dict[str, str]) -> None:
        self.tokens = clusters
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.objects: dict[str, dict[tuple[str, str], dict[str, Any]]] = {
                c: {} for c in self.tokens}
            self.requests: list[tuple[str, str]] = []

    def put(self, cluster: str, obj: dict[str, Any]) -> None:
        meta = obj["metadata"]
        with self.lock:
            self.objects[cluster][(meta["namespace"], meta["name"])] = obj

    def reads(self, cluster: str) -> int:
        with self.lock:
            return sum(1 for c, _ in self.requests if c == cluster)

    def app(self) -> Starlette:
        def auth(request: Request, cluster: str) -> Response | None:
            if cluster not in self.tokens:
                return JSONResponse({"kind": "Status", "code": 404}, status_code=404)
            if request.headers.get("authorization") != f"Bearer {self.tokens[cluster]}":
                return JSONResponse({"kind": "Status", "code": 401,
                                     "message": "Unauthorized"}, status_code=401)
            return None

        async def listing(request: Request) -> Response:
            cluster, ns = request.path_params["cluster"], request.path_params["ns"]
            with self.lock:
                self.requests.append((cluster, request.url.path))
            denied = auth(request, cluster)
            if denied:
                return denied
            with self.lock:
                items = [copy.deepcopy(o) for (n, _), o in self.objects[cluster].items()
                         if n == ns]
            return JSONResponse({"apiVersion": "argoproj.io/v1alpha1", "kind": "RolloutList",
                                 "items": items})

        async def single(request: Request) -> Response:
            cluster, ns = request.path_params["cluster"], request.path_params["ns"]
            with self.lock:
                self.requests.append((cluster, request.url.path))
            denied = auth(request, cluster)
            if denied:
                return denied
            with self.lock:
                obj = copy.deepcopy(self.objects[cluster].get((ns, request.path_params["name"])))
            if obj is None:
                return JSONResponse({"kind": "Status", "code": 404, "reason": "NotFound"},
                                    status_code=404)
            return JSONResponse(obj)

        base = "/{cluster}/apis/argoproj.io/v1alpha1/namespaces/{ns}/rollouts"
        return Starlette(routes=[Route(base, listing, methods=["GET"]),
                                 Route(base + "/{name}", single, methods=["GET"])])


def kubeconfig(base_url: str, tokens: dict[str, str], contexts: dict[str, str]) -> str:
    """Kubeconfig text with ``contexts`` (context name -> cluster key) on the fake API."""
    import yaml

    return yaml.safe_dump({
        "apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": c, "cluster": {"server": f"{base_url}/{c}"}} for c in tokens],
        "users": [{"name": f"{c}-admin", "user": {"token": t}} for c, t in tokens.items()],
        "contexts": [{"name": ctx, "context": {"cluster": c, "user": f"{c}-admin"}}
                     for ctx, c in contexts.items()],
        "current-context": next(iter(contexts)),
    })


# ---------------------------------------------------------------- Spinnaker driver


class SpinnakerDriver:
    """Plays Spinnaker's side of an execution against the stand-in: the webhook stage call
    and the recorded Echo events (ids substituted)."""

    def __init__(self, gate: FakeGate, standin_url: str) -> None:
        self.gate = gate
        self.standin = httpx.Client(base_url=standin_url, timeout=10)

    def close(self) -> None:
        self.standin.close()

    def webhook_stage(self, ex: Execution) -> httpx.Response:
        variables = ex.config["variables"]
        payload = {
            "releaseId": ex.parameters.get("releaseId"), "repo": ex.parameters.get("repo"),
            "sha": ex.parameters.get("sha"), "manifestRef": variables.get("manifestRef"),
            "namespace": variables.get("namespace"),
            "accounts": [variables.get("accountA"), variables.get("accountB")],
            "executionId": ex.id, "application": ex.application,
        }
        recorded_headers = dict(SHAPES["reference"]["webhook_request"]["headers"])
        headers = {"Content-Type": "application/json",
                   "User-Agent": recorded_headers.get("User-Agent", "okhttp"),
                   "X-Release-Id": str(ex.parameters.get("releaseId"))}
        return httpx.post(variables["callbackUrl"], json=payload, headers=headers, timeout=10)

    @staticmethod
    def events(ex: Execution, which: str = "reference") -> list[dict[str, Any]]:
        rec = SHAPES[which]["echo"]
        text = json.dumps(rec["events"]).replace(rec["executionId"], ex.id)
        events = json.loads(text)
        for event in events:
            execution = event["content"]["execution"]
            execution["application"] = ex.application
            execution["name"] = ex.name
            execution["trigger"]["parameters"] = dict(ex.parameters)
            event["details"]["application"] = ex.application
            event["eventId"] = f"{event['eventId']}-{ex.id}"
        return events

    def send(self, events: list[dict[str, Any]]) -> list[httpx.Response]:
        return [self.standin.post("/spinnaker/events", json=e,
                                  headers={"User-Agent": "okhttp/3.14.9"}) for e in events]

    def notify(self, cluster: str, event: str, *, rollout: str = "release-app",
               namespace: str = "release-app", step: int | None = None,
               header: str | None = None) -> httpx.Response:
        body: dict[str, Any] = {"cluster": cluster, "event": event, "rollout": rollout,
                                "namespace": namespace}
        if step is not None:
            body["step"] = str(step)
        return self.standin.post(f"/rollouts/{cluster}", json=body,
                                 headers={"X-Mockyard-Cluster": header or cluster})
