"""The GHES emulator: one ASGI application serving REST, git smart HTTP, raw files and admin.

    emulator = GhesEmulator(data_dir=..., sink=runtime.sink("ghes"), config_dir=".../config")
    app = emulator.app            # plain ASGI; mount anywhere or serve standalone

URL layout (relative to wherever the app is mounted):

* ``/api/v3/...``                         REST
* ``/<owner>/<repo>.git/...`` (or no .git)  git smart HTTP (``info/refs``, ``git-upload-pack``,
  ``git-receive-pack``)
* ``/raw/<owner>/<repo>/<ref>/<path>`` and ``/<owner>/<repo>/raw/<ref>/<path>``  raw files
* ``/__ghes/...``                         admin (healthz, reset, baseline, repos, reconcile)

By ``Host``, the subdomain-isolation names (ghes/isolation.py): ``api.<host>/...`` is REST
without the prefix, ``raw.<host>/<owner>/<repo>/<ref>/<path>`` a raw file, every other
isolation subdomain a 501 that names it. ``/__ghes/...`` answers on all of them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router
from starlette.types import Receive, Scope, Send

from mockyard_emulators.core import EventSink
from mockyard_emulators.core.config import ConfigRegistry, content_hash
from mockyard_emulators.core.service import ServiceLayer
from mockyard_emulators.ghes.config import GhesConfig, events_never_sent, load_config
from mockyard_emulators.ghes.gitexec import GitBinary
from mockyard_emulators.ghes.githttp import GitHttpBridge, match_git_path
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.isolation import REFUSED, SERVED, split_host
from mockyard_emulators.ghes.protection_admin import protection_admin_routes, unimplemented_note
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest import build_registry
from mockyard_emulators.ghes.rest.core import (
    ApiError,
    ApiResponse,
    Ctx,
    RateLimiter,
    RateState,
    parse_accept,
    service_error,
)
from mockyard_emulators.ghes.rest.render import Urls
from mockyard_emulators.ghes.service import GhesService, ServiceError, now_iso

log = logging.getLogger(__name__)

API_PREFIX = "/api/v3"
ADMIN_PREFIX = "/__ghes"
API_VERSION = "2022-11-28"
CONFIG_FILE = "ghes.yaml"
SEED_DIR = "ghes"


class GhesEmulator:
    def __init__(
        self,
        *,
        data_dir: str | Path,
        sink: EventSink,
        config: GhesConfig | None = None,
        config_dir: str | Path | None = None,
        git: str | None = None,
        clock: Callable[[], str] = now_iso,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sink = sink
        self.binary = GitBinary.locate(git)
        self.config_dir = Path(config_dir) if config_dir is not None else None
        seed_root = self.config_dir / SEED_DIR if self.config_dir else None
        self.service = GhesService(
            binary=self.binary,
            data_dir=self.data_dir,
            sink=sink,
            config=config,
            seed_root=seed_root,
            clock=clock,
        )
        self.registry = build_registry()
        self.bridge = GitHttpBridge(self.service)
        self.rate = RateLimiter(self.service.config.rate_limit.limit)
        self.config_registry: ConfigRegistry | None = None
        self._explicit_config = config is not None
        if self.config_dir is not None and config is None:
            self.config_registry = ConfigRegistry(self.config_dir, sink, "ghes")
            self.config_registry.register("ghes", CONFIG_FILE, self._load_config_section)
            self.config_registry.register(
                "ghes-seeds", f"{SEED_DIR}/", self._load_seed_section, seed_tree=True
            )
        self._applied_fingerprint: str | None = None
        self.events_never_sent: dict[str, list[str]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = False
        self._start_lock: asyncio.Lock | None = None
        self._admin = self._build_admin()
        from mockyard_emulators.ghes.faults import GhesErrors

        self.layer = ServiceLayer("ghes", ADMIN_PREFIX, errors=GhesErrors(self), sink=sink)
        """Faults and the call journal (``/__ghes/faults``, ``/__ghes/calls``; docs/runtime.md)."""

    @property
    def events(self) -> Any:
        """The domain-event bus (``subscribe(handler, kinds)``)."""
        return self.service.events

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._started:
            return
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._started:
                return
            self._loop = asyncio.get_running_loop()
            if self.config_registry is not None:
                status = await asyncio.to_thread(self.config_registry.reconcile, force=True)
                rejected = [
                    f"{n}: {s.get('error')}"
                    for n, s in status["sections"].items()
                    if s and s["status"] == "rejected"
                ]
                if rejected:
                    raise RuntimeError("GHES config rejected: " + "; ".join(rejected))
            else:
                await self.service.reset()
                self.service.publish_baseline()
            self._started = True

    async def reset(self) -> None:
        """Restore the seeded state (``reset()`` of the reset protocol)."""
        await self.start()
        await self.service.reset()
        self.rate.reset()
        self.layer.reset()

    def publish_baseline(self) -> None:
        """Emit every baseline entity (after the epoch bump): repositories and config status."""
        if self.config_registry is not None:
            self.sink.emit(
                "ghes.config.baseline",
                {},
                entity=self.config_registry.status_entity,
                state=self.config_registry.status(),
            )
        self.service.publish_baseline()

    async def reconcile(self) -> dict[str, Any]:
        if self.config_registry is None:
            return {"component": "ghes", "sections": {}, "detail": "explicit config"}
        return await asyncio.to_thread(self.config_registry.reconcile)

    # ------------------------------------------------------------------------ config

    def _fingerprint(self) -> str:
        assert self.config_dir is not None
        return content_hash(self.config_dir / CONFIG_FILE) + content_hash(
            self.config_dir / SEED_DIR, seed_tree=True
        )

    def _apply_from_disk(self) -> dict[str, Any]:
        """Runs on a worker thread (ConfigRegistry loaders are synchronous)."""
        assert self.config_dir is not None
        fingerprint = self._fingerprint()
        config = load_config(self.config_dir / CONFIG_FILE)
        if fingerprint == self._applied_fingerprint:
            return {"unchanged": True}
        loop = self._loop
        if loop is None:
            raise RuntimeError("emulator not started")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("reconcile must run on a worker thread (use reconcile())")
        future = asyncio.run_coroutine_threadsafe(
            self.service.apply_config(config, self.config_dir / SEED_DIR), loop
        )
        detail = future.result(timeout=300)
        never = events_never_sent(config.apps)
        if never:  # declared (real App definitions list them), accepted, never delivered
            detail = {**detail, "events_never_sent": never}
        self.events_never_sent = never
        self.rate = RateLimiter(config.rate_limit.limit)
        self._applied_fingerprint = fingerprint
        return detail

    def _load_config_section(self, path: Path) -> dict[str, Any]:
        return self._apply_from_disk()

    def _load_seed_section(self, path: Path) -> dict[str, Any]:
        return self._apply_from_disk()

    # ------------------------------------------------------------------------- ASGI

    async def app(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        await self.start()
        await self.layer(scope, receive, send, self._route)

    def _main_hosts(self) -> frozenset[str]:
        """Names that are the instance itself even when they start with an isolation label."""
        cfg = self.service.config
        names = {cfg.enterprise.hostname.lower()}
        if cfg.external_url:
            names.add((urlsplit(cfg.external_url).hostname or "").lower())
        return frozenset(names)

    def locate(self, scope: Scope) -> tuple[str | None, str, str]:
        """``(isolation subdomain or None, Host without that subdomain, path below the mount
        point)`` of a request."""
        root = scope.get("root_path", "")
        path = scope["path"]
        rel = path[len(root) :] if root and path.startswith(root) else path
        host = _header(scope, "host")
        if not host:
            server = scope.get("server") or ("localhost", 80)
            host = f"{server[0]}:{server[1]}"
        label, base = split_host(host, self._main_hosts())
        return label, base, rel

    async def _route(self, scope: Scope, receive: Receive, send: Send) -> None:
        root = scope.get("root_path", "")
        label, _, rel = self.locate(scope)
        if rel.startswith(ADMIN_PREFIX + "/") or rel == ADMIN_PREFIX:
            child = dict(scope)
            child["root_path"] = root + ADMIN_PREFIX
            child["path"] = rel[len(ADMIN_PREFIX) :] or "/"
            await self._admin(child, receive, send)
        elif label == "api":
            await self._rest(scope, receive, send, rel, prefix="")
        elif label == "raw":
            parts = [unquote(p) for p in rel.strip("/").split("/")]
            if len(parts) >= 4:
                await self._raw(scope, receive, send, parts[0], parts[1], parts[2:])
            else:
                await Response("404: Not Found", 404, media_type="text/plain")(
                    scope, receive, send)
        elif label is not None:
            await self._unserved(scope, receive, send, label, rel)
        elif rel == API_PREFIX or rel.startswith(API_PREFIX + "/"):
            await self._rest(scope, receive, send, rel)
        elif (raw := self._raw_target(rel)) is not None:
            await self._raw(scope, receive, send, *raw)
        elif (m := match_git_path(rel)) is not None:
            identity = self.service.auth.from_header(_header(scope, "authorization"))
            await self.bridge(scope, receive, send, m, identity)
        else:
            await Response("Not Found\n", 404, media_type="text/plain")(scope, receive, send)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self.start()
                except Exception as exc:  # pragma: no cover - reported to the server
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    def urls(self, scope: Scope) -> Urls:
        """URLs for the answer to this request. A request to an isolation subdomain
        (``api.<host>``) gets the URLs of ``<host>``; one to ``api.<host>`` gets API URLs in
        that form."""
        label, host, _ = self.locate(scope)
        cfg = self.service.config
        if cfg.external_url:
            web = cfg.external_url.rstrip("/")
            host = web.split("://", 1)[-1].split("/", 1)[0]
        else:
            web = f"{scope.get('scheme', 'http')}://{host}{scope.get('root_path', '')}"
        return Urls(web, host, isolated=cfg.enterprise.subdomain_isolation,
                    api_host=label == "api")

    async def _unserved(
        self, scope: Scope, receive: Receive, send: Send, label: str, rel: str
    ) -> None:
        """An isolation subdomain the emulator has no equivalent for: answered here (501),
        never forwarded."""
        host = _header(scope, "host") or label
        body = {
            "message": (
                f"The Mockyard GHES emulator does not serve {host} ({REFUSED[label]}; GHES "
                f"subdomain isolation). Served subdomains: {', '.join(SERVED)}."
            ),
            "documentation_url": "https://docs.github.com/enterprise-server@3.16/admin/"
            "configuring-settings/hardening-security-for-your-enterprise/"
            "enabling-subdomain-isolation",
            "status": "501",
        }
        self.service.sink.emit(
            "ghes.subdomain.unserved",
            {"subdomain": label, "host": host, "method": scope["method"], "path": rel,
             "status": 501},
        )
        await JSONResponse(body, 501)(scope, receive, send)

    # -------------------------------------------------------------------------- REST

    def _rate_state(self, scope: Scope, identity: Identity, count: bool) -> RateState | None:
        if not self.service.config.rate_limit.enabled:
            return None
        key = identity.login or f"ip:{(scope.get('client') or ('?', 0))[0]}"
        st = self.rate.state(key, identity.authenticated, time.time())
        if count:
            st.used += 1
        return st

    async def _rest(
        self, scope: Scope, receive: Receive, send: Send, rel: str, prefix: str = API_PREFIX
    ) -> None:
        """``prefix`` is what precedes the API path in ``rel``: nothing on ``api.<host>``."""
        started = time.monotonic()
        svc = self.service
        request = Request(scope, receive)
        method = scope["method"]
        request_id = svc.next_request_id()
        identity = svc.auth.from_header(request.headers.get("authorization"))
        api_path = rel[len(prefix) :] or "/"
        if api_path != "/":
            api_path = api_path.rstrip("/") or "/"
        media = parse_accept(request.headers.get("accept"))
        urls = self.urls(scope)
        rate = self._rate_state(scope, identity, count=api_path != "/rate_limit")
        match = self.registry.match(method, api_path)
        operation_id = match.operation_id if match else None
        unimplemented: int | None = None
        try:
            if rate is not None and rate.used > rate.limit:
                raise ApiError(
                    403,
                    f"API rate limit exceeded for {identity.login or 'this IP address'}.",
                )
            if identity.kind == "invalid":
                raise ApiError(401, identity.error or "Bad credentials")
            if match is None or match.method_mismatch:
                raise ApiError(404, "Not Found")
            if match.route is None:
                unimplemented = svc.record_unimplemented(
                    method, api_path, operation_id, identity, request_id
                )
                raise ApiError(
                    501,
                    f"The Mockyard GHES emulator does not implement {operation_id} "
                    f"({method} {api_path})." + unimplemented_note(operation_id),
                )
            ctx = Ctx(request, svc, identity, match, request_id, urls, media, rel, rate)
            resp = await match.route.handler(ctx)
        except ApiError as exc:
            resp = self._error(exc, match.docs_url if match else self.registry.docs_root)
        except ServiceError as exc:
            resp = self._error(service_error(exc), match.docs_url if match else "")
        except Exception:
            log.exception("GHES handler failed: %s %s", method, api_path)
            resp = self._error(ApiError(500, "Server Error"), self.registry.docs_root)
        response = self._finish(request, resp, media, identity, request_id, rate)
        data: dict[str, Any] = {
            "method": method,
            "path": api_path,
            "status": response.status_code,
            "operation_id": operation_id,
            "identity": identity.to_event(),
            "request_id": request_id,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
        }
        if unimplemented is not None:
            data["unimplemented"] = unimplemented
        # Reported before the response is sent, so a client that got its answer can rely on
        # the event being in the journal.
        svc.sink.emit("ghes.api.request", data, correlation=request_id)
        await response(scope, receive, send)

    @staticmethod
    def _error(exc: ApiError, docs_url: str) -> ApiResponse:
        body: dict[str, Any] = {"message": exc.message}
        if exc.errors is not None:
            body["errors"] = exc.errors
        body["documentation_url"] = docs_url or "https://docs.github.com/enterprise-server@3.16/rest"
        body["status"] = str(exc.status)
        return ApiResponse(body, status=exc.status, headers=dict(exc.headers))

    def _finish(
        self,
        request: Request,
        resp: ApiResponse,
        media: Any,
        identity: Identity,
        request_id: str,
        rate: RateState | None,
    ) -> Response:
        headers: dict[str, str] = {
            "Server": "GitHub.com",
            "X-GitHub-Enterprise-Version": self.service.config.version,
            "X-GitHub-Request-Id": request_id,
            "X-GitHub-Media-Type": media.header(),
            "X-GitHub-Api-Version-Selected": API_VERSION,
            "Vary": "Accept, Authorization, Cookie, X-GitHub-OTP",
            "Cache-Control": (
                "private, max-age=60, s-maxage=60"
                if identity.authenticated
                else "public, max-age=60, s-maxage=60"
            ),
        }
        if identity.authenticated:
            headers["X-OAuth-Scopes"] = ", ".join(identity.scopes)
            headers["X-Accepted-OAuth-Scopes"] = ""
        if rate is not None:
            headers.update(
                {
                    "X-RateLimit-Limit": str(rate.limit),
                    "X-RateLimit-Remaining": str(rate.remaining),
                    "X-RateLimit-Reset": str(rate.reset),
                    "X-RateLimit-Used": str(rate.used),
                    "X-RateLimit-Resource": rate.resource,
                }
            )
        if resp.link:
            headers["Link"] = resp.link
        headers.update(resp.headers)
        if resp.status == 204:
            return Response(None, 204, headers=headers)
        if resp.raw is not None:
            body = resp.raw
        else:
            body = json.dumps(resp.body, separators=(",", ":"), ensure_ascii=False).encode()
        if request.method in ("GET", "HEAD") and resp.status == 200:
            etag = 'W/"' + hashlib.sha256(body).hexdigest() + '"'
            headers["ETag"] = etag
            inm = request.headers.get("if-none-match")
            if inm and _etag_matches(inm, etag):
                for h in ("Content-Type",):
                    headers.pop(h, None)
                return Response(None, 304, headers=headers)
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(body))
            return Response(None, resp.status, headers=headers, media_type=resp.content_type)
        return Response(body, resp.status, headers=headers, media_type=resp.content_type)

    # --------------------------------------------------------------------------- raw

    @staticmethod
    def _raw_target(rel: str) -> tuple[str, str, list[str]] | None:
        parts = [unquote(p) for p in rel.strip("/").split("/")]
        if len(parts) >= 5 and parts[0] == "raw":
            return parts[1], parts[2], parts[3:]
        if len(parts) >= 5 and parts[2] == "raw":
            return parts[0], parts[1], parts[3:]
        return None

    async def _raw(
        self, scope: Scope, receive: Receive, send: Send, owner: str, name: str, rest: list[str]
    ) -> None:
        svc = self.service
        request = Request(scope, receive)
        auth = request.headers.get("authorization")
        if not auth and request.query_params.get("token"):
            auth = f"token {request.query_params['token']}"
        identity = svc.auth.from_header(auth)
        repo = svc.store.get(owner, name)
        status = 404
        response: Response = Response("404: Not Found", 404, media_type="text/plain")
        if repo is not None and svc.can_read(repo, identity):
            found = await self._raw_lookup(repo, rest)
            if found is not None:
                status = 200
                response = Response(
                    found,
                    200,
                    media_type="text/plain; charset=utf-8",
                    headers={
                        "X-GitHub-Enterprise-Version": svc.config.version,
                        "ETag": '"' + hashlib.sha256(found).hexdigest() + '"',
                    },
                )
        svc.sink.emit(
            "ghes.raw.request",
            {
                "repo": f"{owner}/{name}",
                "path": "/".join(rest),
                "status": status,
                "identity": identity.to_event(),
            },
        )
        await response(scope, receive, send)

    async def _raw_lookup(self, repo: RepoMeta, rest: list[str]) -> bytes | None:
        git = self.service.store.git(repo)
        if await git.is_empty():
            return None
        for i in range(len(rest) - 1, 0, -1):
            ref = "/".join(rest[:i])
            sha = await git.resolve_commit(ref)
            if sha is None:
                continue
            entry = await git.entry_at(sha, "/".join(rest[i:]))
            if entry is None or entry.type != "blob":
                return None
            return await git.cat_blob(entry.sha)
        return None

    # ------------------------------------------------------------------------- admin

    def _build_admin(self) -> Router:
        async def healthz(request: Request) -> JSONResponse:
            stats = self.sink.stats()
            return JSONResponse(
                {
                    "ok": bool(stats.get("healthy", True)) and self._started,
                    "started": self._started,
                    "git": self.binary.version,
                    "repositories": len(self.service.store.all()),
                    "sink": stats,
                    "domain_event_failures": self.service.events.failures,
                    "webhooks": self.service.webhooks.stats(),
                }
            )

        async def reset(request: Request) -> JSONResponse:
            await self.reset()
            baseline = request.query_params.get("baseline", "1") != "0"
            if baseline:
                self.publish_baseline()
            return JSONResponse({"ok": True, "baseline": baseline, "repos": self._repo_list()})

        async def baseline(request: Request) -> JSONResponse:
            self.publish_baseline()
            return JSONResponse({"ok": True})

        async def repos(request: Request) -> JSONResponse:
            out = []
            for r in self.service.store.all():
                out.append(await self.service.snapshot(r))
            return JSONResponse({"repositories": out})

        async def reconcile(request: Request) -> JSONResponse:
            try:
                return JSONResponse(await self.reconcile())
            except Exception as exc:
                return JSONResponse({"error": str(exc)}, status_code=500)

        async def operations(request: Request) -> JSONResponse:
            return JSONResponse(
                {
                    "source": self.registry.source,
                    "operations": [
                        {"method": r.method, "path": r.path, "operation_id": r.operation_id}
                        for r in self.registry.operations()
                    ],
                }
            )

        hooks = self.service.webhooks
        apps = self.service.apps

        def bad(message: str, status: int = 404) -> JSONResponse:
            return JSONResponse({"error": message}, status_code=status)

        async def deliveries(request: Request) -> JSONResponse:
            q = request.query_params
            items = sorted(hooks.deliveries.values(), key=lambda d: d.id)
            if q.get("event"):
                items = [d for d in items if d.event == q["event"]]
            if q.get("action"):
                items = [d for d in items if d.action == q["action"]]
            if q.get("app_id"):
                items = [d for d in items if str(d.app_id) == q["app_id"]]
            if q.get("hook_id"):  # organization and repository webhooks
                items = [d for d in items if d.app_id is None and str(d.hook_id) == q["hook_id"]]
            if q.get("status") in ("success", "failure"):
                items = [d for d in items if d.ok == (q["status"] == "success")]
            if q.get("after"):
                items = [d for d in items if d.id > int(q["after"])]
            return JSONResponse({"deliveries": [
                {**d.full(), "app_id": d.app_id, "hook_id": d.hook_id, "error": d.error}
                for d in items
            ], "queued": hooks.stats()["queued"]})

        async def delivery(request: Request) -> JSONResponse:
            d = hooks.deliveries.get(int(request.path_params["n"]))
            if d is None:
                return bad("no such delivery")
            return JSONResponse({**d.full(), "app_id": d.app_id, "hook_id": d.hook_id,
                                 "error": d.error})

        async def redeliver(request: Request) -> JSONResponse:
            job = hooks.redeliver(int(request.path_params["n"]))
            if job is None:
                return bad("no such delivery, or the app webhook is inactive")
            return JSONResponse({"guid": job.guid}, status_code=202)

        async def drain(request: Request) -> JSONResponse:
            timeout = float(request.query_params.get("timeout", "30"))
            return JSONResponse({"drained": await hooks.drain(timeout), **hooks.stats()})

        def app_of(request: Request) -> Any:
            return apps.apps.get(int(request.path_params["app_id"]))

        async def ping(request: Request) -> JSONResponse:
            app = app_of(request)
            if app is None:
                return bad("no such app")
            job = hooks.ping(app)
            if job is None:
                return bad("the app has no active webhook URL", 422)
            return JSONResponse({"guid": job.guid}, status_code=202)

        async def installation_event(request: Request) -> JSONResponse:
            app = app_of(request)
            inst = app.installations.get(int(request.path_params["iid"])) if app else None
            if app is None or inst is None:
                return bad("no such app or installation")
            body = await request.json() if await request.body() else {}
            action = body.get("action", "created")
            if action not in ("created", "deleted"):
                return bad("action must be created or deleted", 422)
            owner = self.service.config.users[0].login
            sender = Identity("user", login=body.get("sender", owner))
            job = hooks.installation_event(app, inst, action, sender)
            if job is None:
                return bad("the app has no active webhook URL", 422)
            return JSONResponse({"guid": job.guid}, status_code=202)

        async def mint(request: Request) -> JSONResponse:
            app = app_of(request)
            inst = app.installations.get(int(request.path_params["iid"])) if app else None
            if app is None or inst is None:
                return bad("no such app or installation")
            body = await request.json() if await request.body() else {}
            try:
                token, _ = apps.mint(app, inst, body)
            except ServiceError as exc:
                return bad(exc.message, exc.status)
            return JSONResponse({"token": token.token, "expires_at": token.expires_at},
                                status_code=201)

        async def requested_action(request: Request) -> JSONResponse:
            """Simulate a user clicking a check run action button in GitHub's UI."""
            pp = request.path_params
            repo = self.service.store.get(pp["owner"], pp["repo"])
            run = self.service.checks.run(repo, int(pp["run_id"])) if repo else None
            if repo is None or run is None:
                return bad("no such repository or check run")
            body = await request.json() if await request.body() else {}
            login = body.get("sender") or self.service.config.users[0].login
            if self.service.account(login) is None:
                return bad(f"unknown sender {login!r}", 422)
            try:
                await self.service.checks.request_action(
                    repo, run, str(body.get("identifier", "")), Identity("user", login=login),
                    None)
            except ServiceError as exc:
                return bad(exc.message, exc.status)
            return JSONResponse({"ok": True}, status_code=202)

        return Router(
            routes=[
                Route("/repos/{owner}/{repo}/check-runs/{run_id:int}/requested-action",
                      requested_action, methods=["POST"]),
                Route("/deliveries", deliveries, methods=["GET"]),
                Route("/deliveries/{n:int}", delivery, methods=["GET"]),
                Route("/deliveries/{n:int}/redeliver", redeliver, methods=["POST"]),
                Route("/webhooks/drain", drain, methods=["POST"]),
                Route("/apps/{app_id:int}/ping", ping, methods=["POST"]),
                Route("/apps/{app_id:int}/installations/{iid:int}/event", installation_event,
                      methods=["POST"]),
                Route("/apps/{app_id:int}/installations/{iid:int}/token", mint,
                      methods=["POST"]),
                Route("/healthz", healthz, methods=["GET"]),
                Route("/reset", reset, methods=["POST"]),
                Route("/baseline", baseline, methods=["POST"]),
                Route("/repos", repos, methods=["GET"]),
                Route("/reconcile", reconcile, methods=["POST"]),
                Route("/operations", operations, methods=["GET"]),
                *protection_admin_routes(self.service),
            ]
        )

    def _repo_list(self) -> list[dict[str, Any]]:
        return [
            {"full_name": r.full_name, "refs": self.service.seeded_shas.get(r.full_name, {})}
            for r in self.service.store.all()
        ]


def _header(scope: Scope, name: str) -> str | None:
    key = name.encode()
    for k, v in scope.get("headers", []):
        if k.lower() == key:
            return v.decode("latin-1")
    return None


def _etag_matches(header: str, etag: str) -> bool:
    def norm(tag: str) -> str:
        tag = tag.strip()
        return tag[2:] if tag.startswith("W/") else tag

    if header.strip() == "*":
        return True
    return any(norm(t) == norm(etag) for t in header.split(","))


def build_ghes_app(emulator: GhesEmulator) -> Callable[[Scope, Receive, Send], Any]:
    return emulator.app
