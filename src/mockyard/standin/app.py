"""The stand-in's HTTP surface (Starlette)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mockyard.standin.config import StandinConfig
from mockyard.standin.service import Clock, JenkinsHook, Reply, Standin

log = logging.getLogger("mockyard.standin.http")


def _reply(reply: Reply) -> JSONResponse:
    return JSONResponse(reply.body, status_code=reply.status)


def _headers(request: Request) -> dict[str, str]:
    return {k.lower(): v for k, v in request.headers.items()}


def create_app(cfg: StandinConfig, *, clock: Clock | None = None,
               jenkins: JenkinsHook | None = None) -> Starlette:
    """The ASGI app; the :class:`Standin` instance is ``app.state.standin`` once started."""
    holder: dict[str, Standin] = {}

    def standin() -> Standin:
        return holder["s"]

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        service = Standin(cfg, clock=clock, jenkins=jenkins)
        holder["s"] = service
        app.state.standin = service
        await service.start()
        log.info("started", extra={"gate": cfg.gate.url, "ghes": cfg.github.api_url,
                                   "targets": [t.account for t in cfg.kube.targets]})
        try:
            yield
        finally:
            await service.stop()

    async def github_webhook(request: Request) -> JSONResponse:
        return _reply(await standin().github_webhook(_headers(request), await request.body()))

    async def webhook_stage(request: Request) -> JSONResponse:
        return _reply(await standin().webhook_stage(_headers(request), await request.body()))

    async def echo(request: Request) -> JSONResponse:
        return _reply(await standin().echo_event(await request.body()))

    async def rollouts(request: Request) -> JSONResponse:
        cluster = request.path_params.get("cluster", "")
        return _reply(await standin().rollout_notification(cluster, _headers(request),
                                                           await request.body()))

    async def releases(request: Request) -> JSONResponse:
        s = standin()
        return JSONResponse({"releases": [r.summary() for r in s.releases.values()]})

    async def release(request: Request) -> JSONResponse:
        found = standin().releases.get(request.path_params["rid"])
        if found is None:
            return JSONResponse({"error": "unknown release"}, status_code=404)
        return JSONResponse(found.to_dict())

    async def deliveries(request: Request) -> JSONResponse:
        return JSONResponse({"deliveries": list(standin().deliveries.values())})

    async def unmatched(request: Request) -> JSONResponse:
        return JSONResponse({"unmatched": standin().unmatched})

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse(standin().health())

    async def reset(request: Request) -> JSONResponse:
        return JSONResponse(await standin().reset())

    async def admin_config(request: Request) -> JSONResponse:
        s = standin()
        if request.method == "GET":
            return JSONResponse(s.runtime_config())
        try:
            body: Any = await request.json()
        except ValueError:
            return JSONResponse({"error": "body is not JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"}, status_code=400)
        try:
            return JSONResponse(s.set_runtime_config(body))
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def admin_reconcile(request: Request) -> JSONResponse:
        return JSONResponse(await standin().reconcile_once())

    routes = [
        Route("/github/webhook", github_webhook, methods=["POST"]),
        Route("/github/deliveries", deliveries, methods=["GET"]),
        Route("/spinnaker/webhook-stage", webhook_stage, methods=["POST"]),
        Route("/spinnaker/events", echo, methods=["POST"]),
        # Real Echo posts to "<url>/" (its REST client appends a slash): accept both.
        Route("/spinnaker/events/", echo, methods=["POST"]),
        Route("/rollouts", rollouts, methods=["POST"]),
        Route("/rollouts/{cluster}", rollouts, methods=["POST"]),
        Route("/releases", releases, methods=["GET"]),
        Route("/releases/{rid}", release, methods=["GET"]),
        Route("/unmatched", unmatched, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/admin/reset", reset, methods=["POST"]),
        Route("/admin/config", admin_config, methods=["GET", "POST"]),
        Route("/admin/reconcile", admin_reconcile, methods=["POST"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)
