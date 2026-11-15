"""Spinnaker Gate client: application, v2 template, templated pipeline, trigger, execution.

Every request and every response shape handled here follows the Spinnaker 1.25.4 golden
capture under ``fixtures/spinnaker/1.25.4/gate-api/`` (file names in the docstrings; the full
list is in docs/standin.md). Gate authentication: none (placeholder assumption).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from mockyard.standin.config import GateConfig, HttpConfig
from mockyard.standin.outbound import OutboundError, Sleep, body_of, call

TASK_TERMINAL = frozenset({"SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED", "FAILED_CONTINUE",
                           "SKIPPED"})
EXECUTION_TERMINAL = frozenset({"SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED"})


class GateError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def error_message(body: Any) -> str:
    """Gate's error bodies: ``{timestamp, status, error, message}``, and when Gate relays a
    downstream error ``message: "400 "`` with the downstream JSON as a string in ``body``
    (``28-template-get-unknown.json``, ``34-plan-missing-variable.json``)."""
    if not isinstance(body, dict):
        return str(body) if body else "no body"
    message = str(body.get("message") or body.get("error") or "").strip()
    inner = body.get("body")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    if isinstance(inner, dict):
        parts = [str(inner.get("message") or "").strip()]
        for err in inner.get("errors") or []:
            if isinstance(err, dict):
                parts.append(str(err.get("cause") or err.get("message") or ""))
            else:
                parts.append(str(err))
        detail = "; ".join(p for p in parts if p)
        if detail:
            return detail
    return message or "no message"


def task_error(task: dict[str, Any]) -> str:
    """Why a task ended TERMINAL: the ``exception`` variable's ``details.errors``
    (``24-template-create-duplicate.json``)."""
    for var in task.get("variables") or []:
        if var.get("key") == "exception" and isinstance(var.get("value"), dict):
            details = var["value"].get("details") or {}
            errors = details.get("errors") or []
            if errors:
                return "; ".join(str(e) for e in errors)
            if details.get("error"):
                return str(details["error"])
    return f"task {task.get('name') or task.get('id')} ended {task.get('status')}"


def execution_id_from_ref(ref: str) -> str:
    """``{"ref": "/pipelines/01M78AKG5J94R63YK8R70KQM29"}`` (``40-trigger-by-name.json``)."""
    return ref.rstrip("/").rsplit("/", 1)[-1]


class Gate:
    def __init__(self, cfg: GateConfig, http: HttpConfig, client: httpx.AsyncClient, *,
                 sleep: Sleep, monotonic: Callable[[], float]) -> None:
        self.cfg = cfg
        self.http = http
        self.client = client
        self.sleep = sleep
        self.monotonic = monotonic
        self.base = cfg.url.rstrip("/")

    async def _call(self, method: str, path: str, *, retry: bool = True,
                    **kw: Any) -> httpx.Response:
        statuses = (502, 503, 504) if retry else ()
        return await call(self.client, "gate", method, self.base + path, self.http,
                          retry_statuses=statuses, retry_transport=retry, sleep=self.sleep, **kw)

    def _fail(self, what: str, resp: httpx.Response) -> GateError:
        body = body_of(resp)
        return GateError(f"{what}: Gate answered {resp.status_code}: {error_message(body)}",
                         resp.status_code, body)

    async def _until(self, what: str, probe: Callable[[], Any]) -> Any:
        """Poll ``probe`` (async, returns a value or None) every ``poll_interval`` until it
        returns a value or ``visibility_timeout`` passes."""
        deadline = self.monotonic() + self.cfg.visibility_timeout
        attempts = 0
        while True:
            attempts += 1
            value = await probe()
            if value is not None:
                return value
            if self.monotonic() >= deadline:
                raise GateError(f"{what}: not visible after {self.cfg.visibility_timeout:g}s "
                                f"({attempts} polls)")
            await self.sleep(self.cfg.poll_interval)

    # ------------------------------------------------------------------- application

    async def application_exists(self, app: str) -> bool:
        """``GET /applications/{app}``: 200 with ``{name, attributes, clusters}``
        (``12-application.json``) or 404 ``Application not found`` (``08-...unknown.json``).
        A pipeline saved for an unknown application is stored but the application does not
        appear (``06``, ``07``, ``09``), so the application must exist before the save."""
        resp = await self._call("GET", f"/applications/{app}")
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise self._fail(f"GET /applications/{app}", resp)

    async def wait_task(self, ref: str) -> dict[str, Any]:
        """``GET /tasks/{id}`` until a terminal ``status`` (``11-create-application-task``)."""
        task_id = execution_id_from_ref(ref)

        async def probe() -> dict[str, Any] | None:
            resp = await self._call("GET", f"/tasks/{task_id}")
            if resp.status_code != 200:
                return None
            body = resp.json()
            return body if body.get("status") in TASK_TERMINAL else None

        return await self._until(f"task {task_id}", probe)

    async def ensure_application(self, app: str, email: str) -> str:
        """Returns ``"existing"`` or ``"created"``. Create = ``POST /applications/{app}/tasks``
        with one ``createApplication`` job (``10-create-application.json``) -> ``{"ref":
        "/tasks/<id>"}``; then the task, then the application itself, become visible."""
        if await self.application_exists(app):
            return "existing"
        body = {
            "job": [{
                "type": "createApplication",
                "application": {"name": app, "email": email, "cloudProviders": "kubernetes",
                                "instancePort": 80},
                "user": self.cfg.user,
            }],
            "application": app,
            "description": f"Create Application: {app}",
        }
        resp = await self._call("POST", f"/applications/{app}/tasks", json=body, retry=False)
        if resp.status_code != 200 or not isinstance(body_of(resp), dict):
            raise self._fail(f"create application {app}", resp)
        task = await self.wait_task(resp.json()["ref"])
        if task.get("status") != "SUCCEEDED":
            raise GateError(f"create application {app}: {task_error(task)}", body=task)

        async def visible() -> bool | None:
            return True if await self.application_exists(app) else None

        await self._until(f"application {app}", visible)
        return "created"

    # ---------------------------------------------------------------------- template

    async def template(self, template_id: str) -> dict[str, Any] | None:
        """``GET /v2/pipelineTemplates/{id}``: 200 with the template (``17-template-get``),
        404 with Front50's ``No item found in cache`` relayed in ``body`` (``28``)."""
        resp = await self._call("GET", f"/v2/pipelineTemplates/{template_id}")
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 404:
            return None
        raise self._fail(f"GET template {template_id}", resp)

    async def _template_task(self, what: str, resp: httpx.Response) -> dict[str, Any]:
        """Create and update answer HTTP 200 with the finished task even when it failed:
        ``status: TERMINAL`` plus an ``exception`` variable (``24-template-create-duplicate``);
        a wrong schema is a plain 500 (``29``)."""
        body = body_of(resp)
        if resp.status_code != 200 or not isinstance(body, dict):
            raise self._fail(what, resp)
        if body.get("status") not in TASK_TERMINAL and body.get("id"):
            body = await self.wait_task(f"/tasks/{body['id']}")
        if body.get("status") != "SUCCEEDED":
            raise GateError(f"{what}: {task_error(body)}", resp.status_code, body)
        return body

    async def ensure_template(self, template: dict[str, Any]) -> str:
        """``POST /v2/pipelineTemplates/create`` (``14``) when absent, else
        ``POST /v2/pipelineTemplates/update/{id}`` (``18``). Returns ``created``/``updated``."""
        tid = template["id"]
        if await self.template(tid) is None:
            resp = await self._call("POST", "/v2/pipelineTemplates/create", json=template,
                                    retry=False)
            await self._template_task(f"create template {tid}", resp)
            return "created"
        resp = await self._call("POST", f"/v2/pipelineTemplates/update/{tid}", json=template)
        await self._template_task(f"update template {tid}", resp)
        return "updated"

    # ---------------------------------------------------------------------- pipeline

    async def pipeline_config(self, app: str, name: str) -> dict[str, Any] | None:
        """``GET /applications/{app}/pipelineConfigs/{name}`` (``38-pipeline-config``). Not
        found: 404, or 200 with an empty body; both mean "not visible (yet)"."""
        resp = await self._call("GET", f"/applications/{app}/pipelineConfigs/{name}")
        if resp.status_code in (404, 204) or (resp.status_code == 200 and not resp.content):
            return None
        if resp.status_code != 200:
            raise self._fail(f"GET pipeline config {app}/{name}", resp)
        body = resp.json()
        return body if isinstance(body, dict) and body.get("name") == name else None

    @staticmethod
    def templated_pipeline(app: str, name: str, template_id: str, variables: dict[str, Any],
                           pipeline_id: str | None = None) -> dict[str, Any]:
        """The save body of ``36-save-templated-pipeline.json`` (plus ``id`` on an update, so
        Front50 replaces the existing config instead of adding a second one by that name)."""
        body: dict[str, Any] = {
            "schema": "v2",
            "application": app,
            "name": name,
            "template": {
                "artifactAccount": "front50ArtifactCredentials",
                "reference": f"spinnaker://{template_id}",
                "type": "front50/pipelineTemplate",
            },
            "variables": variables,
            "exclude": [],
            "triggers": [],
            "parameterConfig": [],
            "notifications": [],
            "stages": [],
            "type": "templatedPipeline",
            "limitConcurrent": False,
            "keepWaitingPipelines": False,
        }
        if pipeline_id:
            body["id"] = pipeline_id
        return body

    async def save_pipeline(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /pipelines`` answers 200 with no body before the config is readable
        (``36``; ``visibility-timing.json``: visible about 0.3 s after the save returned), 400
        with a message for bad input (``62``, ``65``). Polls the config until it carries the
        saved variables; returns it (with its ``id``)."""
        resp = await self._call("POST", "/pipelines", json=body)
        if resp.status_code >= 300:
            raise self._fail(f"save pipeline {body['application']}/{body['name']}", resp)
        app, name, variables = body["application"], body["name"], body.get("variables")

        async def visible() -> dict[str, Any] | None:
            cfg = await self.pipeline_config(app, name)
            if cfg and cfg.get("variables") == variables:
                return cfg
            return None

        return await self._until(f"pipeline {app}/{name} after save", visible)

    async def trigger(self, app: str, name: str, parameters: dict[str, Any]) -> str:
        """``POST /pipelines/{app}/{name}`` with ``{type: manual, user, parameters}`` -> 202
        ``{"ref": "/pipelines/<executionId>"}`` (``40``); 404 for an unknown pipeline or
        application (``45``, ``46``); 400 when the config cannot be planned (``66``). A
        missing required parameter still answers 202 (``43``): the execution fails later.
        Not retried on transport errors (a lost answer could mean a second execution)."""
        body = {"type": "manual", "user": self.cfg.user, "parameters": parameters}
        resp = await self._call("POST", f"/pipelines/{app}/{name}", json=body, retry=False)
        data = body_of(resp)
        if resp.status_code not in (200, 202) or not isinstance(data, dict) or "ref" not in data:
            raise self._fail(f"trigger {app}/{name}", resp)
        return execution_id_from_ref(data["ref"])

    async def execution(self, execution_id: str) -> dict[str, Any] | None:
        """``GET /pipelines/{id}`` (``54-execution-get``); 404 ``Pipeline not found`` (``55``)."""
        resp = await self._call("GET", f"/pipelines/{execution_id}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise self._fail(f"GET execution {execution_id}", resp)
        return resp.json()


__all__ = ["EXECUTION_TERMINAL", "Gate", "GateError", "OutboundError", "error_message",
           "execution_id_from_ref", "task_error"]
