"""Gate-shaped HTTP API (Gate 1.21.0, Spinnaker 1.25.4) plus the emulator admin API.

Every endpoint names the recording it follows (``fixtures/spinnaker/1.25.4/gate-api/<n>``);
docs/spinnaker.md has the table. Anything else answers ``501`` with an emulator body and is
reported as ``spinnaker/unimplemented/<n>``.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mockyard_emulators.core import entity_path
from mockyard_emulators.spinnaker.auth import Identity, identity_of, user_name
from mockyard_emulators.spinnaker.compat import check_document, check_pipeline
from mockyard_emulators.spinnaker.expressions import off_loop, reaches_url
from mockyard_emulators.spinnaker.model import (
    COMPLETED,
    STAGE_KEYS,
    TERMINAL,
    Execution,
    Stage,
    allowed_accounts_order,
    java_bool,
    jmap,
    new_uuid,
    now_ms,
    ulid,
)
from mockyard_emulators.spinnaker.templates import (
    PlanError,
    execution_stage_order,
    is_templated,
    plan,
    plan_for_endpoint,
    template_reference,
    validate_template,
)

if TYPE_CHECKING:
    from mockyard_emulators.spinnaker.app import SpinnakerEmulator

log = logging.getLogger(__name__)
FRONT50 = "http://spin-front50.spinnaker.svc.cluster.local:8080"
ORCA = "http://spin-orca.spinnaker.svc.cluster.local:8083"
JSON_TYPE = "application/json;charset=UTF-8"

GATE_HEADERS = [
    ("access-control-allow-credentials", "true"),
    ("access-control-allow-origin", "*"),
    ("access-control-allow-methods", "POST, GET, OPTIONS, DELETE, PUT, PATCH"),
    ("access-control-max-age", "3600"),
    ("access-control-allow-headers",
     "x-requested-with, content-type, authorization, X-RateLimit-App, X-Spinnaker-Priority"),
    ("access-control-expose-headers", "X-AUTH-REDIRECT-URL"),
    ("vary", "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"),
]
SECURITY_HEADERS = [
    ("x-content-type-options", "nosniff"),
    ("x-xss-protection", "1; mode=block"),
    ("cache-control", "no-cache, no-store, max-age=0, must-revalidate"),
    ("pragma", "no-cache"),
    ("expires", "0"),
    ("x-frame-options", "DENY"),
]
"""Response headers of every recorded Gate exchange (e.g. ``40-trigger-by-name.json``)."""

TEMPLATE_KEY_ORDER = ["pipeline", "schema", "metadata", "variables", "lastModifiedBy", "id",
                      "protect", "tag", "updateTs"]
CONFIG_KEY_ORDER = ["schema", "template", "keepWaitingPipelines", "variables",
                    "parameterConfig", "lastModifiedBy", "index", "triggers", "type",
                    "limitConcurrent", "application", "name", "stages", "exclude", "id",
                    "updateTs", "notifications"]
"""Front50's key order in ``38-pipeline-config.json``."""


class GateHttpError(Exception):
    def __init__(self, response: Response) -> None:
        super().__init__(response.status_code)
        self.response = response


def json_response(body: Any, status: int = 200) -> Response:
    data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    return Response(data, status_code=status, media_type=None,
                    headers={"content-type": JSON_TYPE})


def empty(status: int = 200) -> Response:
    """``200`` with ``content-length: 0`` and no content type (``36-save-...``, ``59``)."""
    return Response(b"", status_code=status, media_type=None)


def gate_error(status: int, message: str, *, body: Any = None, url: str | None = None
               ) -> Response:
    out: dict[str, Any] = {"timestamp": now_ms(), "status": status,
                           "error": HTTPStatus(status).phrase, "message": message}
    if body is not None:
        out["body"] = body if isinstance(body, str) else json.dumps(body,
                                                                    separators=(",", ":"))
    if url is not None:
        out["url"] = url
    return json_response(out, status)


def _iso_now() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}" \
        + "+00:00"


def downstream_404(message: str, url: str, *, iso: bool = True) -> Response:
    """Gate relaying a downstream 404: ``message: "404 "`` and the body as a string (``27``)."""
    body = {"timestamp": _iso_now() if iso else now_ms(), "status": 404, "error": "Not Found",
            "message": message}
    return gate_error(404, "404 ", body=json.dumps(body, separators=(",", ":")), url=url)


def sort_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: sort_keys(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [sort_keys(v) for v in value]
    return value


def ordered(record: Mapping[str, Any], order: list[str]) -> dict[str, Any]:
    out = {k: record[k] for k in order if k in record}
    out.update({k: v for k, v in record.items() if k not in out})
    return out


def stored_template(body: Mapping[str, Any], *, tag: str | None = None) -> dict[str, Any]:
    """How Front50 returns a saved template (``17-template-get.json``): content with sorted
    keys, plus ``lastModifiedBy`` and ``updateTs`` (second precision)."""
    rec = sort_keys(copy.deepcopy(dict(body)))
    rec["lastModifiedBy"] = "anonymous"
    rec["updateTs"] = str(int(time.time()) * 1000)
    rec.setdefault("protect", False)
    del tag  # a tagged GET returns the template without a tag field (gate-api/21)
    return ordered(rec, TEMPLATE_KEY_ORDER)


# ---------------------------------------------------------------------------- orca tasks


def orchestration(*, name: str, application: str, stage_type: str, task_name: str,
                  task_class: str, context: dict[str, Any], status: str,
                  started: int, ended: int | None) -> dict[str, Any]:
    """An ORCHESTRATION as ``GET /tasks/{id}`` shows it (``11-create-application-task``)."""
    oid = ulid(started)
    step = {"id": "1", "implementingClass": task_class, "name": task_name,
            "startTime": started + 60}
    if ended is not None:
        step["endTime"] = ended - 60
    step.update({"status": status, "stageStart": True, "stageEnd": True, "loopStart": False,
                 "loopEnd": False})
    stage: dict[str, Any] = {"id": ulid(started), "refId": "0", "type": stage_type,
                             "name": stage_type, "startTime": started + 30}
    if ended is not None:
        stage["endTime"] = ended - 30
    stage.update({"status": status, "context": context, "outputs": {}, "tasks": [step],
                  "requisiteStageRefIds": []})
    execution: dict[str, Any] = {
        "type": "ORCHESTRATION", "id": oid, "application": application, "buildTime": started,
        "canceled": False, "limitConcurrent": False, "keepWaitingPipelines": False,
        "stages": [stage], "startTime": started + 20}
    if ended is not None:
        execution["endTime"] = ended
    execution.update({
        "status": status, "authentication": {"user": "anonymous", "allowedAccounts": []},
        "origin": "api", "trigger": {
            "type": "manual", "user": "anonymous", "parameters": {}, "artifacts": [],
            "notifications": [], "rebake": False, "dryRun": False, "strategy": False,
            "resolvedExpectedArtifacts": [], "expectedArtifacts": []},
        "description": name, "notifications": [], "initialConfig": {},
        "systemNotifications": []})
    task: dict[str, Any] = {
        "id": oid, "name": name, "application": application, "status": status,
        "variables": [{"key": k, "value": v} for k, v in context.items()],
        "steps": [step], "buildTime": started, "startTime": started + 20}
    if ended is not None:
        task["endTime"] = ended
    task["execution"] = execution
    return task


def _template_exception(kind: str, message: str) -> dict[str, Any]:
    if kind == "duplicate":
        body = {"timestamp": _iso_now(), "status": 400, "error": "Bad Request",
                "message": message}
        return {"exceptionType": "RetrofitError", "shouldRetry": False, "details": {
            "responseBody": json.dumps(body, separators=(",", ":")), "kind": "HTTP",
            "error": "Bad Request", "errors": [message],
            "url": f"{FRONT50}/v2/pipelineTemplates", "status": 400},
            "operation": "createPipelineTemplate", "timestamp": now_ms()}
    if kind == "npe":
        return {"exceptionType": "NullPointerException", "shouldRetry": False, "details": {
            "stackTrace": "java.lang.NullPointerException\n\tat com.netflix.spinnaker.orca."
                          "pipelinetemplate.tasks.v2.SaveV2PipelineTemplateTask.validate("
                          "SaveV2PipelineTemplateTask.java:32)\n",
            "error": "Unexpected Task Failure", "errors": []},
            "operation": "createPipelineTemplate", "timestamp": now_ms()}
    return {"exceptionType": "IllegalArgumentException", "shouldRetry": False, "details": {
        "error": "Unexpected Task Failure", "errors": [message]},
        "operation": "createPipelineTemplate", "timestamp": now_ms()}


# --------------------------------------------------------------------------------- the API


class Gate:
    def __init__(self, emu: SpinnakerEmulator) -> None:
        self.emu = emu

    @property
    def store(self) -> Any:
        return self.emu.store

    @property
    def timing(self) -> Any:
        return self.emu.config.timing

    def _reset_since(self, generation: int, what: str) -> bool:
        """A reset happened while the request waited: its write belongs to the old epoch and
        is dropped (the request is answered as accepted; assumed)."""
        if self.store.generation == generation:
            return False
        log.debug("%s straddled a reset: not stored", what)
        return True

    # ------------------------------------------------------------- body parsing

    @staticmethod
    async def body(request: Request, *, optional: bool = False) -> Any:
        raw = await request.body()
        if not raw.strip():
            if optional:
                return None
            raise GateHttpError(empty(400))
        try:
            return json.loads(raw)
        except ValueError:
            # 30-template-create-malformed-json, 47, 64: 400 with an empty body
            raise GateHttpError(empty(400)) from None

    # ------------------------------------------------------------- applications

    async def applications(self, request: Request) -> Response:
        """``GET /applications``: Front50 applications and applications seen in deployed
        monikers (``01``, ``09``, ``13``: ``{name, accounts}`` entries from Clouddriver)."""
        out: dict[str, dict[str, Any]] = {}
        accounts: dict[str, set[str]] = {}
        for rec in self.store.applied_records():
            app = None
            try:
                app = rec.execution_id and self.store.executions[rec.execution_id].application
            except KeyError:
                app = None
            if app:
                accounts.setdefault(app, set()).add(rec.account)
        for name, accts in accounts.items():
            out[name] = {"name": name, "accounts": ",".join(sorted(accts))}
        for name, attrs in self.store.applications.items():
            entry = dict(attrs)
            if name in out:
                entry["accounts"] = out[name]["accounts"]
            out[name] = entry
        from mockyard_emulators.spinnaker.auth import readable_applications

        return json_response(readable_applications(self.emu, request.scope,
                                                   [out[k] for k in sorted(out)]))

    async def application(self, request: Request) -> Response:
        name = request.path_params["app"]
        attrs = self.store.applications.get(name)
        if attrs is None:
            return gate_error(404, f"Application not found (id: {name})")
        return json_response({"name": name, "attributes": attrs, "clusters": {}})

    async def application_tasks(self, request: Request) -> Response:
        """``POST /applications/{app}/tasks`` (``10``): ``{"ref": "/tasks/<id>"}``; the task
        is SUCCEEDED after ``timing.orca_task`` and the application exists from then on."""
        app = request.path_params["app"]
        body = await self.body(request)
        jobs = body.get("job") or [] if isinstance(body, Mapping) else []
        job = jobs[0] if jobs and isinstance(jobs[0], Mapping) else {}
        jtype = job.get("type")
        if jtype not in ("createApplication", "updateApplication", "deleteApplication"):
            return self.unimplemented_response(request, f"application task type {jtype!r}")
        spec = dict(job.get("application") or {"name": app})
        user = str(job.get("user") or "anonymous")
        description = str(body.get("description") or f"Create Application: {app}")
        started = now_ms()
        previous = self.store.applications.get(app) or {}
        new_state = dict(spec)
        new_state["user"] = user
        context = {"notification.type": "upsertapplication" if jtype != "deleteApplication"
                   else "deleteapplication", "application": spec, "user": user,
                   "newState": jmap(new_state, deep=False), "application.name": app,
                   "previousState": previous}
        task_class = "com.netflix.spinnaker.orca.applications.tasks." + (
            "UpsertApplicationTask" if jtype != "deleteApplication"
            else "DeleteApplicationTask")
        running = orchestration(name=description, application=app, stage_type=jtype,
                                task_name=jtype, task_class=task_class, context=context,
                                status="RUNNING", started=started, ended=None)
        self.store.put_task(running)
        generation = self.store.generation

        async def finish() -> None:
            await self.timing.sleep(self.timing.orca_task)
            if self._reset_since(generation, f"application task {jtype} {app}"):
                return
            if jtype == "deleteApplication":
                self.store.applications.pop(app, None)
                self.emu.sink.emit("spinnaker.application.deleted", {"application": app},
                                   entity=entity_path("spinnaker", "applications", app),
                                   deleted=True)
            else:
                attrs = {"name": app, "email": spec.get("email", ""),
                         "updateTs": str(int(time.time()) * 1000),
                         "lastModifiedBy": "anonymous",
                         "cloudProviders": spec.get("cloudProviders", ""),
                         "trafficGuards": [], "instancePort": spec.get("instancePort"),
                         "user": user}
                attrs.update({k: v for k, v in spec.items() if k not in attrs})
                self.store.put_application(app, attrs)
            done = orchestration(name=description, application=app, stage_type=jtype,
                                 task_name=jtype, task_class=task_class, context=context,
                                 status="SUCCEEDED", started=started, ended=now_ms())
            done["id"] = done["execution"]["id"] = running["id"]
            self.store.put_task(done)

        self.emu.track(asyncio.create_task(finish()))
        return json_response({"ref": f"/tasks/{running['id']}"})

    async def task(self, request: Request) -> Response:
        tid = request.path_params["id"]
        task = self.store.tasks.get(tid)
        if task is None:
            return gate_error(404, f"Task not found (id: {tid})")
        return json_response(task)

    # ------------------------------------------------------------- templates

    def _template_task(self, *, verb: str, template: Mapping[str, Any], status: str,
                       exception: dict[str, Any] | None, extra: dict[str, Any],
                       started: int) -> dict[str, Any]:
        name_text = (template.get("metadata") or {}).get("name") or template.get("id")
        blob = base64.b64encode(json.dumps(sort_keys(dict(template)),
                                           separators=(",", ":")).encode()).decode()
        if verb == "delete":
            context = dict(extra)
            context["user"] = "anonymous"
            return orchestration(
                name=f"Delete pipeline template '{template.get('id')}'",
                application="spinnaker", stage_type="deleteV2PipelineTemplate",
                task_name="deletePipelineTemplate",
                task_class="com.netflix.spinnaker.orca.pipelinetemplate.tasks.v2."
                           "DeleteV2PipelineTemplateTask",
                context=context, status=status, started=started, ended=now_ms())
        context: dict[str, Any] = {"pipelineTemplate": blob}
        if exception is not None:
            context["exception"] = exception
        else:
            context.update(extra)
        context["user"] = "anonymous"
        cls = "Create" if verb == "create" else "Update"
        return orchestration(
            name=f"{cls} pipeline template '{name_text}'", application="global",
            stage_type=f"{verb}V2PipelineTemplate", task_name=f"{verb}PipelineTemplate",
            task_class=f"com.netflix.spinnaker.orca.pipelinetemplate.tasks.v2."
                       f"{cls}V2PipelineTemplateTask",
            context=context, status=status, started=started, ended=now_ms())

    async def template_create(self, request: Request) -> Response:
        """``14`` (200 + SUCCEEDED task), ``24`` (duplicate: 200 + TERMINAL), ``29`` (wrong
        schema: 500), ``30`` (malformed: 400 empty), ``31`` (no id: 200 + TERMINAL)."""
        return await self._template_save(request, "create", None)

    async def template_update(self, request: Request) -> Response:
        return await self._template_save(request, "update", request.path_params["id"])

    async def _template_save(self, request: Request, verb: str, tid: str | None) -> Response:
        body = await self.body(request)
        if not isinstance(body, Mapping):
            return empty(400)
        if body.get("schema") != "v2":
            return gate_error(500, "Pipeline template schema version is invalid")
        tag = request.query_params.get("tag")
        started = now_ms()
        generation = self.store.generation
        await self.timing.sleep(self.timing.orca_task)
        problem = validate_template(body)
        exception = None
        if problem == "missing id":
            exception = _template_exception("npe", "")
        elif problem:
            exception = _template_exception("invalid", problem)
        elif verb == "create" and not tag and self.store.template(str(body["id"])) is not None:
            exception = _template_exception(
                "duplicate", f"A pipeline template with the id {body['id']} already exists")
        elif verb == "update" and self.store.template(str(tid or body.get("id"))) is None:
            exception = _template_exception(
                "invalid", f"No pipeline template found with id {tid or body.get('id')}")
        status = "TERMINAL" if exception else "SUCCEEDED"
        ident = str(body.get("id") or "")
        extra: dict[str, Any] = {"pipelineTemplate.id": f"{ident}:{tag}" if tag else ident,
                                 "notification.type": f"{verb}pipelinetemplate"}
        if tag:
            extra["tag"] = tag
        if verb == "update":
            extra.update({"skipPlanDependents": False, "id": tid})
        task = self._template_task(verb=verb, template=body, status=status,
                                   exception=exception, extra=extra, started=started)
        if self._reset_since(generation, f"template {verb} {ident}"):
            return json_response(task)
        self.store.put_task(task)
        if not exception:
            self.store.put_template(stored_template(body, tag=tag), tag=tag,
                                    kind=f"spinnaker.template.{verb}d")
        return json_response(task)

    async def template_delete(self, request: Request) -> Response:
        """``26``: 200 with the SUCCEEDED delete task."""
        tid = request.path_params["id"]
        started = now_ms()
        generation = self.store.generation
        await self.timing.sleep(self.timing.orca_task)
        task = self._template_task(verb="delete", template={"id": tid}, status="SUCCEEDED",
                                   exception=None, extra={
                                       "notification.type": "deletepipelinetemplate",
                                       "pipeline.id": tid, "pipelineTemplateId": tid},
                                   started=started)
        if self._reset_since(generation, f"template delete {tid}"):
            return json_response(task)
        self.store.delete_template(tid)
        self.store.put_task(task)
        return json_response(task)

    async def template_list(self, request: Request) -> Response:
        """``15``; ``16``: any ``scopes`` parameter is a 500 (Gate 1.21 ClassCastException)."""
        if "scopes" in request.query_params:
            return gate_error(500, "class [Ljava.lang.Object; cannot be cast to class "
                                   "[Ljava.lang.String; ([Ljava.lang.Object; and "
                                   "[Ljava.lang.String; are in module java.base of loader "
                                   "'bootstrap')")
        out = []
        for tid in sorted(self.store.templates):
            rec = self.store.templates[tid]
            out.append(rec.latest)
            out += [rec.tags[t] for t in sorted(rec.tags)]
        return json_response(out)

    async def template_versions(self, request: Request) -> Response:
        """``22``: ``{id: [versions]}``."""
        out: dict[str, list[Any]] = {}
        for tid in sorted(self.store.templates):
            rec = self.store.templates[tid]
            out[tid] = [rec.tags[t] for t in sorted(rec.tags)] + [rec.latest]
        return json_response(out)

    async def template_get(self, request: Request) -> Response:
        """``17``, ``21`` (``?tag=``), ``27``/``28`` (404 relaying Front50)."""
        tid = request.path_params["id"]
        tag = request.query_params.get("tag")
        template = self.store.template(tid, tag)
        if template is None:
            return downstream_404(f"No item found in cache with id of {tid}",
                                  f"{FRONT50}/v2/pipelineTemplates/{tid}")
        return json_response(template)

    async def template_dependents(self, request: Request) -> Response:
        """``23``/``39``: ``[]`` (recorded empty even with a dependent pipeline saved)."""
        return json_response([])

    async def template_plan(self, request: Request) -> Response:
        """``33`` (plan), ``34`` (missing variable), ``35`` (unknown template),
        ``expressions/07`` (undeclared template variable)."""
        body = await self.body(request)
        if not isinstance(body, Mapping):
            return empty(400)
        url = f"{ORCA}/v2/pipelineTemplates/plan"
        tid, tag = template_reference(body)
        template = self.store.template(tid, tag)
        if template is None:
            inner = {"timestamp": now_ms(), "status": 400, "error": "Bad Request",
                     "message": "Pipeline template is invalid", "errors": [
                         {"severity": "FATAL", "cause": "retrofit.RetrofitError: 404 ",
                          "message": "unexpected error"}]}
            return gate_error(400, "400 ", body=inner, url=url)
        try:
            planned = await off_loop([template, body], plan_for_endpoint, template, body,
                                     self.emu.expressions, timing=self.timing)
        except PlanError as exc:
            if exc.kind == "undeclared_variables":
                inner = {"timestamp": now_ms(), "status": 400, "error": "Bad Request",
                         "message": str(exc), "errors": exc.names}
            else:
                inner = {"timestamp": now_ms(), "status": 400, "error": "Bad Request",
                         "message": "Pipeline template is invalid", "errors": [
                             {"severity": "FATAL", "cause": str(exc),
                              "message": "malformed template configuration"}]}
            return gate_error(400, "400 ", body=inner, url=url)
        return json_response(planned)

    # ------------------------------------------------------------- pipelines

    async def pipeline_save(self, request: Request) -> Response:
        """``36`` (200 empty after ~2.5 s; readable ~0.7 s later), ``06`` (an unknown
        application is not created), ``62`` (unknown template: 400 ``"null"``), ``63``
        (missing variable saves), ``64`` (malformed: 400 empty), ``65`` (no name), ``70``/``71``
        (re-saving a name without its id: 400)."""
        generation = self.store.generation
        body = await self.body(request)
        if not isinstance(body, Mapping):
            return empty(400)
        if not body.get("name") or not body.get("application"):
            return gate_error(400, "A pipeline requires name and application fields")
        app, name = str(body["application"]), str(body["name"])
        if is_templated(body):
            tid, tag = template_reference(body)
            if self.store.template(tid, tag) is None:
                await self.timing.sleep(self.timing.orca_task / 2)
                return gate_error(400, "null")
        existing = self.store.find_pipeline(app, name, by_id=False)
        pid = body.get("id")
        if existing is not None and existing.get("id") != pid:
            await self.timing.sleep(self.timing.save_pipeline)
            return gate_error(400, f"A pipeline with name {name} already exists in "
                                   f"application {app}")
        await self.timing.sleep(self.timing.save_pipeline)
        if self._reset_since(generation, f"pipeline save {app}/{name}"):
            return empty(200)
        cfg = copy.deepcopy(dict(body))
        cfg["id"] = str(pid) if pid else new_uuid()
        if isinstance(cfg.get("variables"), Mapping):
            cfg["variables"] = sort_keys(cfg["variables"])
        cfg["lastModifiedBy"] = user_name(request.scope)
        cfg["updateTs"] = str(int(time.time()) * 1000)
        cfg["index"] = 0  # recomputed on read: position by name (gate-api/67)
        cfg = ordered(cfg, CONFIG_KEY_ORDER)
        visible = self.emu.now() + self.timing.save_visibility
        self.timing.clock.wake_at(visible)
        self.store.put_pipeline(cfg, visible_at=visible)
        return empty(200)

    async def pipeline_configs(self, request: Request) -> Response:
        app = request.path_params["app"]
        return json_response(self._indexed(app))

    def _indexed(self, app: str) -> list[dict[str, Any]]:
        """Visible configs of ``app`` sorted by name, ``index`` = that position (recorded:
        ref-api 0, ref-api-missing-var 1, ref-api-slow 2 whatever the save order)."""
        configs = sorted(self.store.pipelines_of(app, now=self.emu.now()),
                         key=lambda c: str(c.get("name")))
        return [{**c, "index": i} for i, c in enumerate(configs)]

    async def pipeline_config(self, request: Request) -> Response:
        """``38``; not found: 404 (Gate's ``ApplicationController.getPipelineConfig``)."""
        app, name = request.path_params["app"], request.path_params["name"]
        cfg = next((c for c in self._indexed(app) if c.get("name") == name), None)
        if cfg is None:
            return gate_error(404, f"Pipeline config (id: {name}) not found for "
                                   f"Application (id: {app})")
        return json_response(cfg)

    async def pipeline_delete(self, request: Request) -> Response:
        """``68``/``69``: unknown -> 404 relaying Front50."""
        app, name = request.path_params["app"], request.path_params["name"]
        cfg = self.store.find_pipeline(app, name, by_id=False)
        if cfg is None:
            return downstream_404(f"No pipeline found with name '{name}' in application "
                                  f"'{app}'", f"{FRONT50}/pipelines/{app}/{name}")
        self.store.delete_pipeline(str(cfg["id"]))
        return empty(200)

    # ------------------------------------------------------------- triggers

    async def trigger(self, request: Request) -> Response:
        """``40`` (by name), ``41`` (by id): 202 ``{ref}``; ``43`` (missing required parameter
        of a templated pipeline: still 202), ``44`` (no body), ``45``/``46`` (404), ``47``
        (malformed: 400), ``66`` (plan failure: 400 ``"400 "``)."""
        return await self._trigger(request, v2=False)

    async def trigger_v2(self, request: Request) -> Response:
        """``42``: 202 ``{eventId, ref}``; template parameter defaults are applied."""
        return await self._trigger(request, v2=True)

    async def _trigger(self, request: Request, *, v2: bool) -> Response:
        app = request.path_params["app"]
        ident = request.path_params["name"]
        body = await self.body(request, optional=True)
        if body is not None and not isinstance(body, Mapping):
            return empty(400)
        cfg = self.store.find_pipeline(app, ident, now=self.emu.now())
        if cfg is None:
            return gate_error(404, f"Pipeline configuration not found (id: {ident})")
        identity = identity_of(request.scope)
        body = dict(body or {})
        if identity is not None and not body.get("user"):
            body["user"] = identity.user  # PipelineController: trigger.user ?: spinnakerUser
        try:
            execution = await self.emu.create_execution(cfg, body, V2 if v2 else DIRECT,
                                                        identity=identity)
        except GateHttpError as exc:
            return exc.response
        ref = f"/pipelines/{execution.id}"
        if v2:
            return json_response({"eventId": execution.trigger.get("eventId"), "ref": ref}, 202)
        return json_response({"ref": ref}, 202)

    async def webhook(self, request: Request) -> Response:
        """``POST /webhooks/{type}/{source}`` (Gate's WebhookController -> Echo's
        WebhooksController; triggers.py): type ``webhook`` only. Answers
        ``{eventProcessed, eventId}`` at once (assumed: Gate relays Echo's body with 200);
        the matching pipelines start ``timing.webhook_trigger`` later."""
        from mockyard_emulators.spinnaker.triggers import (
            parse_payload,
            webhook_matches,
            webhook_trigger,
        )

        wtype, source = request.path_params["type"], request.path_params["source"]
        if wtype != "webhook":
            return self.unimplemented_response(request, f"webhook type {wtype!r}: only "
                                               "'webhook' triggers are emulated")
        try:
            payload = parse_payload(await request.body())
        except ValueError as exc:
            return gate_error(400, f"Failed to parse payload: {exc}")
        event_id = new_uuid()
        fired: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for cfg in self.store.pipelines_of_all(now=self.emu.now()):
            view: Mapping[str, Any] = cfg
            if is_templated(cfg):
                tid, tag = template_reference(cfg)
                template = self.store.template(tid, tag)
                if template is None:
                    continue
                try:
                    view = plan(template, cfg, self.emu.expressions).pipeline
                except PlanError:
                    continue
            for trig in webhook_matches(view, source, payload):
                fired.append((cfg, webhook_trigger(trig, payload, event_id)))
        self.store.sink.emit("spinnaker.webhook", {
            "source": source, "eventId": event_id, "fired": [
                f"{c.get('application')}/{c.get('name')}" for c, _ in fired]})
        generation = self.store.generation

        async def start() -> None:
            await self.timing.sleep(self.timing.webhook_trigger)
            if self._reset_since(generation, f"webhook {source}"):
                return
            for cfg, body in fired:
                try:
                    await self.emu.create_execution(cfg, body, WEBHOOK)
                except GateHttpError as exc:
                    log.info("webhook %s: %s/%s not started (%s)", source,
                             cfg.get("application"), cfg.get("name"), exc.response.status_code)

        if fired:
            self.emu.track(asyncio.create_task(start()))
        return json_response({"eventProcessed": True, "eventId": event_id})

    # ------------------------------------------------------------- executions

    async def execution_get(self, request: Request) -> Response:
        """``54``; ``55``: 404 ``Pipeline not found (id: ...)``."""
        eid = request.path_params["id"]
        ex = self.store.executions.get(eid)
        if ex is None:
            return gate_error(404, f"Pipeline not found (id: {eid})")
        return json_response(ex.to_json())

    async def executions_list(self, request: Request) -> Response:
        """``48``-``53``: oldest first among the newest ``limit``; ``statuses`` filter;
        ``expand=false`` empties stage contexts; unknown application -> ``[]``."""
        app = request.path_params["app"]
        return self._listing(self.store.executions_of(app), request.query_params, True)

    async def executions_by_config(self, request: Request) -> Response:
        """``GET /executions?pipelineConfigIds=a,b`` (features/limit-concurrent/*/
        *-executions-by-config.json): the same listing over those configs' executions."""
        q = request.query_params
        ids = {i.strip() for i in q.get("pipelineConfigIds", "").split(",") if i.strip()}
        execs = [e for e in list(self.store.executions.values()) if e.pipeline_config_id in ids]
        return self._listing(execs, q, True)

    @staticmethod
    def _listing(execs: list[Execution], q: Any, expand_default: bool) -> Response:
        try:
            limit = int(q.get("limit", "10"))
        except ValueError:
            limit = 10
        statuses = {s.strip() for s in q.get("statuses", "").split(",") if s.strip()}
        expand = q.get("expand", "true" if expand_default else "false").lower() != "false"
        execs = sorted(execs, key=lambda e: (e.build_time, e.id))
        if statuses:
            execs = [e for e in execs if e.status in statuses]
        # ``limit`` applies per pipeline config (stages/pipeline/*/04-executions-list.json:
        # limit=2 lists up to two executions of each config, parents and children).
        by_config: dict[str | None, list[Execution]] = {}
        for e in execs:
            by_config.setdefault(e.pipeline_config_id, []).append(e)
        keep = {id(e) for group in by_config.values()
                for e in (group[-limit:] if limit > 0 else [])}
        execs = [e for e in execs if id(e) in keep]
        # Orca TaskController's startTimeOrId: startTime ascending (none counts as 0, so
        # waiting executions come first), ties by id descending (features/limit-concurrent:
        # C, B waiting, then A running; started ones oldest first, gate-api/48-53).
        execs.sort(key=lambda e: e.id, reverse=True)
        execs.sort(key=lambda e: e.start_time or 0)
        return json_response([e.to_json(expand=expand) for e in execs])

    async def execution_cancel(self, request: Request) -> Response:
        """``59`` (200 empty), ``60`` (finished: 200 again), ``61`` (unknown: 404)."""
        eid = request.path_params["id"]
        ex = self.store.executions.get(eid)
        if ex is None:
            return downstream_404(f"No pipeline found for {eid}",
                                  f"{ORCA}/pipelines/{eid}/cancel?force=false", iso=False)
        reason = request.query_params.get("reason")
        asyncio.create_task(self.emu.executor.cancel(ex, user=user_name(request.scope),
                                                     reason=reason))
        await asyncio.sleep(0)
        return empty(200)

    async def stage_update(self, request: Request) -> Response:
        """``PATCH /pipelines/{id}/stages/{stageId}`` (Deck's "Skip remaining wait" and
        judgment buttons; stages/wait/skip-remaining-wait/04, stages/manual-judgment/*/04):
        the body is merged into the stage context, ``lastModifiedBy`` and ``lastModified``
        are set (user ``anonymous`` even with ``X-SPINNAKER-USER``: no auth), 200 with the
        execution. Unknown execution: 404 (assumed, as ``GET /pipelines/{id}``); unknown
        stage: the execution unchanged (Orca's ``updatePipelineStage``, assumed)."""
        eid = request.path_params["id"]
        ex = self.store.executions.get(eid)
        if ex is None:
            return gate_error(404, f"Pipeline not found (id: {eid})")
        body = await self.body(request)
        if not isinstance(body, Mapping):
            return empty(400)
        stage = ex.stage_by_id(request.path_params["stageId"])
        if stage is not None:
            self.emu.executor.update_stage(ex, stage, dict(body),
                                           user=user_name(request.scope))
        return json_response(ex.to_json())

    async def evaluate_expression(self, request: Request) -> Response:
        """``56`` and ``expressions/corpus-gate-evaluateExpression.json``: ``{result}``, plus
        ``detail`` (the summary) when evaluation failed."""
        eid = request.path_params["id"]
        ex = self.store.executions.get(eid)
        if ex is None:
            return gate_error(404, f"Pipeline not found (id: {eid})")
        expression = request.query_params.get("expression", "")
        body = ex.to_json()
        source = {"expression": expression}
        if reaches_url(source):
            body = copy.deepcopy(body)  # evaluated in a worker thread (off_loop)
        root = self.emu.expressions.execution_variables(body)
        result = await off_loop(source, self.emu.expressions.evaluate, source, root,
                                execution=body, timing=self.timing)
        out: dict[str, Any] = {"result": result.value.get("expression")}
        if result.summary:
            out["detail"] = result.summary
        return json_response(out)

    # ------------------------------------------------------------- credentials

    async def auth_user(self, request: Request) -> Response:
        """``GET /auth/user`` without ``auth.yaml`` (features/auth/anonymous/01, 02); with it
        ``auth.py`` answers before the routes."""
        return json_response({
            "email": "anonymous", "username": "anonymous", "firstName": None, "lastName": None,
            "roles": [], "allowedAccounts": [], "enabled": True, "accountNonExpired": True,
            "credentialsNonExpired": True, "accountNonLocked": True, "authorities": []})

    async def credentials(self, request: Request) -> Response:
        """``02``/``03``: ``[]`` as recorded (Clouddriver's account cache was not warm); with
        ``credentials_visible`` the configured accounts (features/auth/anonymous/03)."""
        if not self.emu.config.credentials_visible:
            return json_response([])
        return json_response([{"name": a.name, "type": "kubernetes",
                               "requiredGroupMembership": [], "permissions": {},
                               "authorized": True}
                              for a in reversed(self.emu.config.accounts.kubernetes)])

    async def credential(self, request: Request) -> Response:
        """``04``: 200 with an empty body."""
        name = request.path_params["name"]
        account = self.emu.config.accounts.kube(name)
        if account is None or not self.emu.config.credentials_visible:
            return empty(200)
        return json_response({"name": name, "type": "kubernetes", "providerVersion": "V2"})

    async def artifact_credentials(self, request: Request) -> Response:
        """``05``: ``{name, type, types}`` per artifact account."""
        types = {"http": ("artifacts-http", ["http/file"]),
                 "github": ("artifacts-github", ["github/file"]),
                 "embedded": ("artifacts-embedded", ["embedded/base64"]),
                 # listed only (no fetcher in the emulator), as gate-api/05 shows them
                 "docker": ("artifacts-docker", ["docker/image"]),
                 "kubernetes": ("artifacts-kubernetes", [
                     "kubernetes/configMap", "kubernetes/deployment",
                     "kubernetes/replicaSet", "kubernetes/secret"]),
                 "gitrepo": ("git/repo", ["git/repo"]),
                 "custom": ("artifacts-custom", ["custom/object"])}
        out = []
        for a in self.emu.config.accounts.artifacts:
            t, ts = types.get(a.type, (a.type, []))
            out.append({"name": a.name, "type": t, "types": ts})
        out.insert(1 if out else 0, {"name": "front50ArtifactCredentials",
                                     "type": "artifacts-front50",
                                     "types": ["front50/pipelineTemplate"]})
        return json_response(out)

    # ------------------------------------------------------------- unimplemented

    def unimplemented_response(self, request: Request, what: str | None = None) -> Response:
        n = self.store.record_unimplemented(request.method, request.url.path)
        message = (f"Mockyard Spinnaker emulator: {request.method} {request.url.path} is not "
                   "implemented" + (f" ({what})" if what else ""))
        return JSONResponse({"error": "Not Implemented", "status": 501, "message": message,
                             "mockyard": {"unimplemented": n, "docs": "docs/spinnaker.md"}},
                            status_code=501)

    async def unimplemented(self, request: Request) -> Response:
        return self.unimplemented_response(request)


# ------------------------------------------------------------------------ execution build


@dataclass(frozen=True)
class TriggerRoute:
    """How an execution is started, given by the caller: a trigger's ``type`` can say anything.
    What ``create_execution`` does differently per route is a field here."""

    saved_config: bool = False
    """Orca gets the *saved* config: it binds that config's artifacts, then the template's
    while planning it (V2PipelineGenerator). Otherwise the planned pipeline is started, and a
    templated one lists its ``source``."""
    template_defaults: bool = True
    """A template's parameter defaults apply (a plain config's always do)."""
    through_echo: bool = False
    """Echo evaluates the expected artifacts against the trigger as given, before defaults."""
    trigger_event: bool = False
    """The trigger gains the event's ids, and the answer does not wait for Orca's: a failed
    start is returned, not raised."""
    child: bool = False
    """The caller passes the complete trigger; artifacts are bound only when there are expected
    ones, and the execution has no ``origin``."""


DIRECT = TriggerRoute(saved_config=True, template_defaults=False)  # gate-api/43, exec-by-id
"""``POST /pipelines/{app}/{nameOrId}``, whatever ``type`` the body has."""
V2 = TriggerRoute(through_echo=True, trigger_event=True)
"""``POST /pipelines/v2/{app}/{name}``."""
WEBHOOK = TriggerRoute(through_echo=True, template_defaults=False)
"""A ``webhook`` trigger fired by ``POST /webhooks/webhook/{source}``."""
PIPELINE_STAGE = TriggerRoute(child=True)
"""A ``pipeline`` stage starting its child."""


def apply_defaults(params: dict[str, Any], parameter_config: list[Mapping[str, Any]]) -> None:
    for p in parameter_config:
        name = p.get("name")
        if name and name not in params and "default" in p:
            params[str(name)] = p.get("default")


def build_trigger(body: Mapping[str, Any]) -> dict[str, Any]:
    trigger: dict[str, Any] = {
        "type": body.get("type") or "manual",
        "user": body.get("user") or "anonymous",
        "parameters": dict(body.get("parameters") or {}),
        "artifacts": list(body.get("artifacts") or []),
        "notifications": list(body.get("notifications") or []),
        "rebake": bool(body.get("rebake", False)),
        "dryRun": bool(body.get("dryRun", False)),
        "strategy": bool(body.get("strategy", False)),
        "resolvedExpectedArtifacts": [],
        "expectedArtifacts": list(body.get("expectedArtifacts") or []),
    }
    for key, value in body.items():
        if key not in trigger:
            trigger[key] = value
    return trigger


def resolve_trigger_artifacts(emu: SpinnakerEmulator, cfg: Mapping[str, Any],
                              sources: list[Mapping[str, Any]], trigger: dict[str, Any], *,
                              given: Mapping[str, Any] | None = None) -> str | None:
    """``ArtifactUtils.resolveArtifacts`` (orca-core 2.19.0), run for every started pipeline:
    each source's ``expectedArtifacts`` are bound against the trigger's artifacts (Echo's
    received artifacts are passed in ``trigger.artifacts`` too); the trigger then carries all
    artifacts, and ``expectedArtifacts`` = ``resolvedExpectedArtifacts`` = the bound expected
    artifacts of the last source. ``given`` (triggers that go through Echo): the trigger before
    parameter defaults, which expressions are evaluated against before binding
    (``ExpectedArtifactExpressionEvaluationPostProcessor``). Returns the startup failure
    message, or None."""
    from mockyard_emulators.spinnaker.artifacts import (
        ArtifactResolutionError,
        execution_artifacts,
        resolve_expected_artifacts,
    )

    def prior() -> list[dict[str, Any]]:
        # getPriorArtifacts: the config's most recent execution (latest startTime).
        runs = [e for e in emu.store.executions.values()
                if e.pipeline_config_id == str(cfg.get("id"))]
        runs.sort(key=lambda e: (e.start_time is not None, e.start_time or 0, e.id))
        return execution_artifacts(runs[-1]) if runs else []

    for source in sources:
        expected = [e for e in source.get("expectedArtifacts") or [] if isinstance(e, Mapping)]
        if given is not None:
            expected = emu.expressions.evaluate(expected, {"trigger": given}).value
        received = [a for a in trigger.get("artifacts") or [] if isinstance(a, Mapping)]
        try:
            artifacts, bound = resolve_expected_artifacts(expected, received, prior)
        except ArtifactResolutionError as exc:
            return str(exc)
        # Jackson writes them from HashMaps (features/triggers/webhook-matching-with-artifacts)
        trigger["artifacts"] = [jmap(a) for a in artifacts]
        trigger["expectedArtifacts"] = [jmap(b) for b in bound]
        trigger["resolvedExpectedArtifacts"] = [jmap(b) for b in bound]
    return None


def _sorted_stages(stages: list[Stage]) -> list[Stage]:
    order = execution_stage_order([{"refId": s.ref_id, "i": i} for i, s in enumerate(stages)])
    return [stages[o["i"]] for o in order]


async def create_execution(emu: SpinnakerEmulator, cfg: Mapping[str, Any], body: Mapping[str, Any],
                           route: TriggerRoute, *, trigger: dict[str, Any] | None = None,
                           identity: Identity | None = None) -> Execution:
    """``body``: the trigger as sent; ``trigger``: the complete one of a ``route.child``."""
    templated = is_templated(cfg)
    if templated:
        tid, tag = template_reference(cfg)
        template = emu.store.template(tid, tag)
        if template is None:
            raise GateHttpError(gate_error(400, "400 "))
        try:
            planned = plan(template, cfg, emu.expressions).pipeline
        except PlanError:
            raise GateHttpError(gate_error(400, "400 ")) from None
        stage_configs = list(planned["stages"])
        param_config = list(planned.get("parameterConfig") or [])
        pipeline = planned
    else:
        stage_configs = [jmap(dict(s)) for s in cfg.get("stages") or []]
        param_config = list(cfg.get("parameterConfig") or [])
        pipeline = dict(cfg)
    report = check_pipeline({**pipeline, "stages": stage_configs}, emu.registry, emu.expressions,
                            application=str(cfg.get("application")))
    blocking = report.blocking
    if blocking and emu.config.strict:
        raise GateHttpError(JSONResponse({
            "error": "Not Implemented", "status": 501,
            "message": "Mockyard Spinnaker emulator cannot run this pipeline: "
                       + "; ".join(blocking),
            "mockyard": {"compatibility": report.to_json()}}, status_code=501))
    if trigger is None:
        trigger = build_trigger(body)
    if route.template_defaults or not templated:
        apply_defaults(trigger.setdefault("parameters", {}), param_config)
    sources = [pipeline]
    if templated and route.saved_config:
        sources = [cfg, template.get("pipeline") or {}]
    given = ({**trigger, "parameters": dict(body.get("parameters") or {})}
             if route.through_echo else None)
    startup_error = None
    if not route.child or pipeline.get("expectedArtifacts"):
        startup_error = await off_loop(
            [[s.get("expectedArtifacts") for s in sources], trigger.get("artifacts")],
            resolve_trigger_artifacts, emu, cfg, sources, trigger, given=given,
            timing=emu.config.timing)
    build = now_ms()
    eid = ulid(build)
    if route.trigger_event:
        trigger.update({"executionId": eid, "eventId": new_uuid(), "enabled": False,
                        "preferred": False})
    stages = []
    # ids are created in config (plan) order, the list is stored sorted by refId
    for sc in stage_configs:
        context = {k: copy.deepcopy(v) for k, v in sc.items() if k not in STAGE_KEYS}
        stages.append(Stage(id=ulid(build), ref_id=str(sc.get("refId")),
                            type=str(sc.get("type")), name=str(sc.get("name") or sc.get("type")),
                            requisite_stage_ref_ids=[str(r) for r in
                                                     sc.get("requisiteStageRefIds") or []],
                            context=jmap(context, deep=False), config=dict(sc)))
    execution = Execution(
        id=eid, application=str(cfg.get("application")), name=str(cfg.get("name")),
        stages=_sorted_stages(stages), trigger=trigger,
        pipeline_config_id=str(cfg.get("id")),
        build_time=build,
        allowed_accounts=allowed_accounts_order(identity.allowed_accounts if identity
                                                else emu.config.accounts.names),
        # ExecutionLauncher.getBoolean over the (planned) pipeline: absent = false for a plain
        # config; templates.plan applies V2SchemaExecutionGenerator's defaults.
        limit_concurrent=java_bool(pipeline.get("limitConcurrent")),
        keep_waiting_pipelines=java_bool(pipeline.get("keepWaitingPipelines")),
        pipeline=dict(pipeline), templated=templated, origin=None if route.child else "api",
        source=pipeline.get("source") if templated and not route.saved_config else None,
        user=None if trigger.get("user") == "[anonymous]" else "anonymous",
        notifications=[dict(n) for n in pipeline.get("notifications") or []
                       if isinstance(n, Mapping)])
    if identity is not None:
        execution.user = identity.user
    if startup_error is not None:  # expressions find only the artifacts that were sent
        execution.trigger = {k: v for k, v in trigger.items() if k in body or k not in (
            "artifacts", "expectedArtifacts", "resolvedExpectedArtifacts")}
        if "expectedArtifacts" not in body:  # resolution never wrote it (recorded)
            trigger.pop("expectedArtifacts", None)
    await emu.executor.prepare(execution)
    if startup_error is not None:
        # ExecutionLauncher.fail -> handleStartupFailure: stored TERMINAL, canceled by
        # "system", never started (no Echo events); Gate answers Orca's 400. Echo doesn't
        # report it: a v2 trigger is still answered 202.
        execution.trigger = {**trigger, **execution.trigger}
        execution.status = TERMINAL
        execution.canceled = True
        execution.canceled_by = "system"
        execution.cancellation_reason = f"Failed on startup: {startup_error}"
        emu.store.add_execution(execution)
        if route.trigger_event:
            return execution
        raise GateHttpError(gate_error(400, "400 "))
    emu.store.add_execution(execution)
    emu.executor.start(execution)
    return execution


# ------------------------------------------------------------------------------ admin API


def build_admin(emu: SpinnakerEmulator) -> Router:
    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": emu.health()["healthy"], "spinnaker": emu.health(),
                             "sink": emu.sink.stats()})

    async def reset(request: Request) -> Response:
        result = await emu.reset()
        emu.sink.flush(5.0)
        return JSONResponse(result)

    async def baseline(request: Request) -> Response:
        result = emu.publish_baseline()
        emu.sink.flush(5.0)
        return JSONResponse(result)

    async def reconcile(request: Request) -> Response:
        return JSONResponse(await emu.reconcile())

    async def check(request: Request) -> Response:
        try:
            doc = json.loads(await request.body())
        except ValueError:
            return JSONResponse({"error": "body must be a JSON template or pipeline"}, 400)
        if not isinstance(doc, Mapping):
            return JSONResponse({"error": "body must be a JSON object"}, 400)
        return JSONResponse(check_document(doc, emu.registry, emu.expressions,
                                           accounts=emu.config.accounts).to_json())

    async def hosts(request: Request) -> Response:
        """``artifacts.yaml`` ``hosts`` plus the runtime aliases (``PUT``: merge
        ``{host: base URL | "ghes"}``, ``"ghes": url`` says where GHES is; null removes)."""
        if request.method == "PUT":
            try:
                body = json.loads(await request.body())
            except ValueError:
                body = None
            if not isinstance(body, Mapping) or not all(
                    v is None or isinstance(v, str) for v in body.values()):
                return JSONResponse({"error": "body must map a host to a URL, ghes or null"},
                                    400)
            for host, target in body.items():
                if target is None:
                    emu.host_aliases.pop(str(host).lower(), None)
                else:
                    emu.host_aliases[str(host).lower()] = target.rstrip("/")
        return JSONResponse({"hosts": {**emu.host_aliases, **emu.config.accounts.hosts},
                             "ghes": emu.ghes_url()})

    async def applied(request: Request) -> Response:
        q = request.query_params
        out = [r.to_json() for r in emu.store.applied_records(q.get("account"))
               if not q.get("execution") or r.execution_id == q.get("execution")]
        return JSONResponse({"applied": out})

    async def echo(request: Request) -> Response:
        q = request.query_params
        out = [d for d in emu.echo.deliveries
               if (not q.get("execution") or d["execution"] == q.get("execution"))
               and (not q.get("type") or d["type"] == q.get("type"))]
        events = [e.body for e in emu.echo.events
                  if not q.get("execution") or e.execution_id == q.get("execution")]
        return JSONResponse({"deliveries": out, "events": events if q.get("bodies") else [],
                             "emitted": [e.type for e in emu.echo.events
                                         if not q.get("execution")
                                         or e.execution_id == q.get("execution")]})

    async def drain(request: Request) -> Response:
        timeout = float(request.query_params.get("timeout", "10"))
        return JSONResponse({"drained": await emu.echo.drain(timeout)})

    async def wait_execution(request: Request) -> Response:
        eid = request.path_params["id"]
        timeout = float(request.query_params.get("timeout", "30"))
        ex = emu.store.executions.get(eid)
        if ex is None:
            return JSONResponse({"error": f"no execution {eid}"}, 404)
        if request.query_params.get("settled") in ("1", "true"):
            # finished *and* settled: siblings canceled, background jobs done, final events
            # emitted (deterministic, whatever the machine speed)
            try:
                await emu.executor.wait(eid, timeout)
            except TimeoutError:
                return JSONResponse({"error": f"execution {eid} not settled"}, 504)
            return JSONResponse(ex.to_json())
        deadline = time.monotonic() + timeout
        while ex.status not in COMPLETED and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        return JSONResponse(ex.to_json())

    async def deployer_objects(request: Request) -> Response:
        from mockyard_emulators.spinnaker.deployer import RecordingDeployer

        dep = emu.deployer
        if not isinstance(dep, RecordingDeployer):
            return JSONResponse({"error": "the deployer is not the recording deployer"}, 409)
        return JSONResponse({acct: [o for o in objs.values()]
                             for acct, objs in dep.objects.items()})

    async def deployer(request: Request) -> Response:
        from mockyard_emulators.spinnaker.deployer import RecordingDeployer

        if not isinstance(emu.deployer, RecordingDeployer):
            return JSONResponse({"error": "the deployer is not the recording deployer"}, 409)
        try:
            emu.deployer.set_up(json.loads(await request.body() or b"{}"))
        except (ValueError, TypeError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, 400)
        return await deployer_objects(request)

    async def clock(request: Request) -> Response:
        """``GET``: now and the hold. ``PUT {"hold": true}`` stops emulated time, ``false``
        lets it run; ``POST {"advance": seconds}`` runs it that much further, holds it there
        and answers then (``"wait": false``: at once)."""
        from mockyard_emulators.spinnaker.clock import VirtualClock

        c = emu.config.timing.clock
        if not isinstance(c, VirtualClock):
            return JSONResponse({"error": "the clock is real time; set timing.clock: virtual "
                                          "in config/spinnaker/spinnaker.yaml"}, 409)
        if request.method != "GET":
            try:
                body = json.loads(await request.body())
                if request.method == "PUT":
                    c.limit = c.now() if {True: True, False: False}[body["hold"]] else None
                elif body.get("wait", True):
                    await c.advance(float(body["advance"]))
                else:
                    c.limit = c.now() + float(body["advance"])
            except (ValueError, TypeError, KeyError, AttributeError):
                return JSONResponse({"error": 'PUT {"hold": true or false} or POST {"advance": '
                                              'seconds, "wait": true or false}'}, 400)
        return JSONResponse({"now": c.now(), "held_at": c.limit})

    async def timing(request: Request) -> Response:
        if request.method == "PUT":
            body = json.loads(await request.body() or b"{}")
            for key, value in body.items():
                if key != "clock" and hasattr(emu.config.timing, key):
                    setattr(emu.config.timing, key, value)
        return JSONResponse(emu.config.timing.to_json())

    async def auth_admin(request: Request) -> Response:
        from mockyard_emulators.spinnaker.auth import admin_answer

        return admin_answer(emu, "/__spinnaker/auth" + request.path_params["rest"])

    return Router(routes=[
        Route("/healthz", healthz),
        Route("/reset", reset, methods=["POST"]),
        Route("/baseline", baseline, methods=["POST"]),
        Route("/reconcile", reconcile, methods=["POST"]),
        Route("/check", check, methods=["POST"]),
        Route("/hosts", hosts, methods=["GET", "PUT"]),
        Route("/applied", applied),
        Route("/echo", echo),
        Route("/echo/drain", drain, methods=["POST"]),
        Route("/executions/{id}/wait", wait_execution),
        Route("/deployer", deployer, methods=["PUT"]),
        Route("/deployer/objects", deployer_objects),
        Route("/clock", clock, methods=["GET", "PUT", "POST"]),
        Route("/timing", timing, methods=["GET", "PUT"]),
        Route("/auth{rest:path}", auth_admin),
    ])


# ------------------------------------------------------------------------------ assembly


Handler = Callable[[Request], Awaitable[Response]]


def build_gate(emu: SpinnakerEmulator) -> ASGIApp:
    gate = Gate(emu)

    def wrap(fn: Handler) -> Handler:
        async def handler(request: Request) -> Response:
            try:
                return await fn(request)
            except GateHttpError as exc:
                return exc.response
            except Exception as exc:  # noqa: BLE001 - a Gate-shaped 500, not a bare one
                log.exception("Gate handler %s failed inside the emulator",
                              getattr(fn, "__name__", fn))
                return gate_error(500, f"Mockyard emulator error: {type(exc).__name__}: {exc}")
        return handler

    G = ["GET"]
    routes = [
        Route("/applications", wrap(gate.applications), methods=G),
        Route("/applications/{app}", wrap(gate.application), methods=G),
        Route("/applications/{app}/tasks", wrap(gate.application_tasks), methods=["POST"]),
        Route("/applications/{app}/pipelineConfigs", wrap(gate.pipeline_configs), methods=G),
        Route("/applications/{app}/pipelineConfigs/{name}", wrap(gate.pipeline_config),
              methods=G),
        Route("/applications/{app}/pipelines", wrap(gate.executions_list), methods=G),
        Route("/tasks/{id}", wrap(gate.task), methods=G),
        Route("/v2/pipelineTemplates", wrap(gate.template_list), methods=G),
        Route("/v2/pipelineTemplates/create", wrap(gate.template_create), methods=["POST"]),
        Route("/v2/pipelineTemplates/plan", wrap(gate.template_plan), methods=["POST"]),
        Route("/v2/pipelineTemplates/versions", wrap(gate.template_versions), methods=G),
        Route("/v2/pipelineTemplates/update/{id}", wrap(gate.template_update),
              methods=["POST"]),
        Route("/v2/pipelineTemplates/{id}/dependents", wrap(gate.template_dependents),
              methods=G),
        Route("/v2/pipelineTemplates/{id}", wrap(gate.template_get), methods=G),
        Route("/v2/pipelineTemplates/{id}", wrap(gate.template_delete), methods=["DELETE"]),
        Route("/pipelineTemplates", wrap(gate.template_list), methods=G),
        Route("/pipelines", wrap(gate.pipeline_save), methods=["POST"]),
        Route("/pipelines/v2/{app}/{name}", wrap(gate.trigger_v2), methods=["POST"]),
        Route("/pipelines/{id}/cancel", wrap(gate.execution_cancel), methods=["PUT"]),
        Route("/pipelines/{id}/stages/{stageId}", wrap(gate.stage_update), methods=["PATCH"]),
        Route("/pipelines/{id}/evaluateExpression", wrap(gate.evaluate_expression),
              methods=G),
        Route("/pipelines/{app}/{name}", wrap(gate.trigger), methods=["POST"]),
        Route("/pipelines/{app}/{name}", wrap(gate.pipeline_delete), methods=["DELETE"]),
        Route("/pipelines/{id}", wrap(gate.execution_get), methods=G),
        Route("/auth/user", wrap(gate.auth_user), methods=G),
        Route("/credentials", wrap(gate.credentials), methods=G),
        Route("/credentials/{name}", wrap(gate.credential), methods=G),
        Route("/artifacts/credentials", wrap(gate.artifact_credentials), methods=G),
        Route("/webhooks/{type}/{source}", wrap(gate.webhook), methods=["POST"]),
        Route("/executions", wrap(gate.executions_by_config), methods=G),
    ]
    router = Router(routes=routes)
    admin = build_admin(emu)
    from mockyard_emulators.spinnaker.auth import gate_hook

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        if path == "/__spinnaker" or path.startswith("/__spinnaker/"):
            child = dict(scope)
            child["root_path"] = scope.get("root_path", "") + "/__spinnaker"
            child["path"] = path[len("/__spinnaker"):] or "/"
            await admin(child, receive, send)
            return
        matched = False
        for route in router.routes:
            match, _ = route.matches(scope)
            if match.name == "FULL":
                matched = True
                break
        request_id = str(uuid.uuid4())

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(k.encode(), v.encode()) for k, v in GATE_HEADERS]
                headers.append((b"x-spinnaker-request-id", request_id.encode()))
                headers += [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS]
                existing = [(k, v) for k, v in message.get("headers", [])
                            if k.lower() not in (b"vary",)]
                message = dict(message)
                message["headers"] = headers + existing
            await send(message)

        hooked = await gate_hook(emu, scope, receive, send_with_headers)
        if hooked is None:
            return
        scope, receive = hooked
        if not matched:
            request = Request(scope, receive)
            response = gate.unimplemented_response(request)
            await response(scope, receive, send_with_headers)
            return
        await router(scope, receive, send_with_headers)

    return app
