"""``webhook`` (synchronous, ``waitForCompletion: false``): one ``createWebhook`` task.

Everything here follows ``reference/run1-webhook-requests.json``, ``reference/run1-final.json``
and ``failures/webhook-*`` (Orca 2.19.0 ``CreateWebhookTask``):

* request: method from ``method`` (default POST), headers ``Accept: application/json,
  application/cbor, application/*+json, text/plain, */*``, the ``customHeaders`` (values as
  text), ``Content-Type: application/json`` with a body, ``User-Agent: okhttp/3.14.9``,
  ``Accept-Encoding: gzip``, ``Connection: Keep-Alive``; compact JSON of ``payload``;
* 2xx: ``webhook = {headers, statusCodeValue, body, statusCode}`` (body parsed when JSON);
* 4xx: TERMINAL at once, ``webhook.error = "Error submitting webhook for pipeline <id> to
  <url> with status code 404."``;
* 5xx and unknown host: ``..., will retry.``, the task runs again every ~10 s until its
  5-minute timeout, then Orca's ``TimeoutException``;
* connection refused, dropped connection, read timeout (~20 s), an illegal URL: TERMINAL at
  once with the Spring/OkHttp error text in ``webhook.error``.
"""

from __future__ import annotations

import asyncio
import http
import json
import socket
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from mockyard_emulators.spinnaker.model import Task, jmap, now_ms
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult

ACCEPT = "application/json, application/cbor, application/*+json, text/plain, */*"
USER_AGENT = "okhttp/3.14.9"
TASK_CLASS = "com.netflix.spinnaker.orca.webhook.tasks.CreateWebhookTask"
_ILLEGAL_URI = set(' "<>\\^`{|}')

SUPPORTED = frozenset({
    "url", "method", "payload", "customHeaders", "waitForCompletion", "statusUrlResolution",
    "failOnFailedExpressions", "notifications", "stageEnabled", "failPipeline",
    "continuePipeline", "completeOtherBranchesThenFail", "comments",
})

TIMEOUT_FRAMES = (
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler.checkForTaskTimeout"
    "(RunTaskHandler.kt:339)\n"
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler.checkForTimeout"
    "(RunTaskHandler.kt:315)\n"
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler.access$checkForTimeout"
    "(RunTaskHandler.kt:75)\n"
)


def status_name(code: int) -> str:
    """Spring ``HttpStatus`` enum name (``OK``, ``NOT_FOUND``, ``INTERNAL_SERVER_ERROR``)."""
    try:
        return http.HTTPStatus(code).name
    except ValueError:
        return str(code)


def duration_words(seconds: float) -> str:
    """commons-lang ``DurationFormatUtils.formatDurationWords`` (leading and trailing zero
    elements suppressed): ``5 minutes 2 seconds``, ``5 minutes``, ``1 second``."""
    total = int(seconds)
    parts = []
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        value, total = divmod(total, size)
        parts.append((value, unit))
    while parts and parts[0][0] == 0:
        parts.pop(0)
    while len(parts) > 1 and parts[-1][0] == 0:
        parts.pop()
    if not parts:
        return "0 seconds"
    return " ".join(f"{v} {u}{'' if v == 1 else 's'}" for v, u in parts)


def timeout_exception(stage_name: str, elapsed: float, timeout: float,
                      task_class: str = "CreateWebhookTask",
                      operation: str = "createWebhook") -> dict[str, Any]:
    """Orca's ``TimeoutException`` as the stage context shows it (``webhook-500-continue``)."""
    msg = (f"{task_class} of stage {stage_name} timed out after {duration_words(elapsed)}. "
           f"pausedDuration: 0 seconds, elapsedTime: {duration_words(elapsed)}, "
           f"timeoutValue: {duration_words(timeout)}")
    return {
        "exceptionType": "TimeoutException",
        "shouldRetry": False,
        "details": {
            "stackTrace": f"com.netflix.spinnaker.orca.exceptions.TimeoutException: {msg}\n"
                          + TIMEOUT_FRAMES,
            "error": "Unexpected Task Failure",
            "errors": [msg],
        },
        "operation": operation,
        "timestamp": now_ms(),
    }


STAGE_TIMEOUT_FRAMES = (
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler$checkForStageTimeout$1.accept"
    "(RunTaskHandler.kt:354)\n"
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler$checkForStageTimeout$1.accept"
    "(RunTaskHandler.kt:75)\n"
    "\tat java.base/java.util.Optional.ifPresent(Optional.java:183)\n"
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler.checkForStageTimeout"
    "(RunTaskHandler.kt:346)\n"
    "\tat com.netflix.spinnaker.orca.q.handler.RunTaskHandler.checkForTimeout"
    "(RunTaskHandler.kt:314)\n"
)
"""The first frames recorded in features/timeouts/*/run-final.json."""


def stage_timeout_exception(stage_name: str, elapsed: float, operation: str
                            ) -> dict[str, Any]:
    """``stageTimeoutMs`` exceeded: ``RunTaskHandler.checkForStageTimeout`` (orca-queue
    2.19.0, line 354) throws ``TimeoutException("Stage <name> timed out after <words>")``;
    recorded in features/timeouts/ (judgment, wait, deployManifest)."""
    msg = f"Stage {stage_name} timed out after {duration_words(elapsed)}"
    return {
        "exceptionType": "TimeoutException",
        "shouldRetry": False,
        "details": {
            "stackTrace": f"com.netflix.spinnaker.orca.exceptions.TimeoutException: {msg}\n"
                          + STAGE_TIMEOUT_FRAMES,
            "error": "Unexpected Task Failure",
            "errors": [msg],
        },
        "operation": operation,
        "timestamp": now_ms(),
    }


def _okhttp_address(url: str) -> str:
    parts = urlsplit(url)
    default = 443 if parts.scheme == "https" else 80
    port = parts.port or default
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}{'' if port == default else f':{port}'}/..."


def _header_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | dict):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


class WebhookStage(StageType):
    type = "webhook"
    task_defs = (TaskDef("createWebhook", TASK_CLASS),)
    supported_keys = SUPPORTED

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        if stage.get("waitForCompletion") in (True, "true"):
            problems.append("webhook.waitForCompletion (status monitoring) is not supported")
        for key in ("failFastStatusCodes", "retryStatusCodes", "cancelEndpoint",
                    "statusEndpoint", "signalCancellation", "payloadDispatch",
                    "statusJsonPath", "progressJsonPath", "successStatuses", "canceledStatuses",
                    "terminalStatuses", "expectedArtifacts", "webhookType"):
            if stage.get(key) not in (None, "", [], False):
                problems.append(f"webhook.{key} is not supported (no recording)")
        return problems

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        timing = run.timing
        started = time.monotonic()
        waited = 0.0
        while True:
            # The whole call (name resolution included) is synchronous in Orca: a cancel
            # cannot interrupt it (cancel-mid-run: the stage stays RUNNING).
            run.interruptible = False
            try:
                result = await self._attempt(run)
            finally:
                run.interruptible = True
            if result is not None:
                return result
            # retryable (5xx, unknown host): wait the backoff, then try again until the
            # timeout. Counted in emulated backoff time, so a scaled run makes the recorded
            # 30 attempts (webhook-500-default) whatever the per-request overhead.
            await run.sleep(timing.webhook_retry)
            waited += timing.webhook_retry
            if waited >= timing.webhook_timeout:
                # Orca notices the timeout at its next run, ~1-2 s past the limit (recorded
                # "5 minutes 1 second" / "5 minutes 2 seconds").
                elapsed = waited + 1.0
                del started
                return TaskResult.fail(exception=timeout_exception(
                    run.stage.name, elapsed, timing.webhook_timeout))

    async def _attempt(self, run: StageRun) -> TaskResult | None:
        ctx = run.context
        execution_id = run.execution.id
        url = str(ctx.get("url") or "")
        method = str(ctx.get("method") or "POST").upper()
        payload = ctx.get("payload")
        error_prefix = (f"An exception occurred for pipeline {execution_id} performing a "
                        f"request to {url}.")
        bad = next((i for i, ch in enumerate(url) if ch in _ILLEGAL_URI), None)
        parts = urlsplit(url)
        if bad is not None or not parts.scheme or not parts.hostname:
            where = bad if bad is not None else 0
            reason = "Illegal character in path" if bad is not None else "URI is not absolute"
            return TaskResult.fail({"webhook": {"error": (
                f"{error_prefix} java.lang.IllegalArgumentException: {reason} at index "
                f"{where}: {url}" if bad is not None else
                f"{error_prefix} java.lang.IllegalArgumentException: {reason}")}})
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            with run.timing.io():
                infos = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM)
            ip = infos[0][4][0]
        except (socket.gaierror, UnicodeError):
            run.update({"webhook": {"error": (
                f"Remote host resolution failure in webhook for pipeline {execution_id} "
                f"to {url}, will retry.")}})
            return None

        headers: list[tuple[str, str]] = [("Accept", ACCEPT)]
        for name, value in (ctx.get("customHeaders") or {}).items():
            headers.append((str(name), _header_text(value)))
        body: bytes | None = None
        if payload is not None and method not in ("GET", "HEAD"):
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            headers.append(("Content-Type", "application/json"))
            headers.append(("Content-Length", str(len(body))))
        elif method in ("POST", "PUT", "PATCH"):
            headers.append(("Content-Length", "0"))
        netloc = parts.netloc.rsplit("@", 1)[-1]
        headers += [("Host", netloc), ("Connection", "Keep-Alive"), ("Accept-Encoding", "gzip"),
                    ("User-Agent", USER_AGENT)]
        timing = run.timing
        client = run.services.http_client()
        request = client.build_request(method, url, content=body)
        request.headers = httpx.Headers(headers)
        io_prefix = f"{error_prefix} org.springframework.web.client.ResourceAccessException: " \
                    f"I/O error on {method} request for \"{url}\": "
        try:
            async def send() -> httpx.Response:
                r = await client.send(request)
                await r.aread()
                return r

            resp = await timing.call(send(), timing.webhook_read_timeout)
        except (TimeoutError, httpx.TimeoutException):
            msg = "timeout; nested exception is java.net.SocketTimeoutException: timeout"
            return TaskResult.fail({"webhook": {"error": io_prefix + msg}})
        except httpx.ConnectError:
            target = f"{host}/{ip}:{port}"
            msg = (f"Failed to connect to {target}; nested exception is "
                   f"java.net.ConnectException: Failed to connect to {target}")
            return TaskResult.fail({"webhook": {"error": io_prefix + msg}})
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
            addr = _okhttp_address(url)
            msg = (f"unexpected end of stream on {addr}; nested exception is "
                   f"java.io.IOException: unexpected end of stream on {addr}")
            return TaskResult.fail({"webhook": {"error": io_prefix + msg}})
        hook = self._response(resp)
        code = resp.status_code
        if 200 <= code < 300:
            return TaskResult.ok({"webhook": hook})
        if 400 <= code < 500:
            hook["error"] = (f"Error submitting webhook for pipeline {execution_id} to {url} "
                             f"with status code {code}.")
            return TaskResult.fail({"webhook": jmap(hook, deep=False)})
        hook["error"] = (f"Error submitting webhook for pipeline {execution_id} to {url} "
                         f"with status code {code}, will retry.")
        run.update({"webhook": jmap(hook, deep=False)})
        return None

    @staticmethod
    def _response(resp: httpx.Response) -> dict[str, Any]:
        headers: dict[str, str] = {}
        for raw_name, raw_value in resp.headers.raw:
            name = raw_name.decode("latin-1")
            value = raw_value.decode("latin-1")
            headers[name] = f"{headers[name]}, {value}" if name in headers else value
        text = resp.text
        body: Any = text if text else None
        if text:
            try:
                body = json.loads(text)
            except ValueError:
                body = text
        return jmap({"headers": jmap(headers), "statusCodeValue": resp.status_code,
                     "body": jmap(body), "statusCode": status_name(resp.status_code)},
                    deep=False)
