"""Organization and repository webhooks (:mod:`mockyard_emulators.ghes.repohooks`): CRUD, config,
pings, deliveries (list, get, redeliver).

Who may manage them (assumed mapping): organization hooks need an organization owner (the
org's ``admins``) or a site admin, installations ``organization_hooks``; repository hooks a
repository admin (:meth:`ProtectionService.is_admin`) or a site admin, installations
``repository_hooks`` (``read`` for GETs, ``write`` otherwise). Others get 404.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlencode

from mockyard_emulators.ghes.repohooks import Hook
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.webhooks import Delivery

routes = RouteTable()

ORG = "/orgs/{org}/hooks"
REPO = "/repos/{owner}/{repo}/hooks"
Scope = Literal["organization", "repository"]


# ------------------------------------------------------------------------------ helpers


def _target(ctx: Ctx, scope: Scope, *, write: bool) -> tuple[str, int]:
    """(owner login, target id) after the permission check."""
    ident = ctx.identity
    levels = ("write", "admin") if write else ("read", "write", "admin")
    if scope == "organization":
        org = ctx.service.account(ctx.params["org"])
        if org is None or org.type != "Organization":
            raise not_found()
        if ident.kind == "installation":
            ok = ident.permission("organization_hooks") in levels
        else:
            admins = {a.lower() for o in ctx.service.config.organizations
                      if o.login.lower() == org.login.lower() for a in o.admins}
            ok = ident.authenticated and (ident.site_admin
                                          or (ident.login or "").lower() in admins)
        if not ok:
            raise not_found()
        return org.login, org.id
    repo = ctx.repo()
    if ident.kind == "installation":
        ok = (ctx.service.apps.identity_covers(ident, repo)
              and ident.permission("repository_hooks") in levels)
    else:
        ok = ident.authenticated and (ident.site_admin
                                      or ctx.service.protection.is_admin(repo, ident))
    if not ok:
        raise not_found()
    return repo.owner, repo.id


def _hook(ctx: Ctx, scope: Scope, *, write: bool) -> Hook:
    _, target = _target(ctx, scope, write=write)
    hook = ctx.service.repo_hooks.get(scope, target, ctx.int_param("hook_id"))
    if hook is None:
        raise not_found()
    return hook


def _invalid(field: str, code: str = "invalid", message: str | None = None) -> ApiError:
    err: dict[str, Any] = {"resource": "Hook", "code": code, "field": field}
    if message:
        err["message"] = message
    return ApiError(422, "Validation Failed", errors=[err])


def _events(value: Any) -> list[str]:
    from mockyard_emulators.ghes.config import APP_EVENTS, GITHUB_EVENTS

    if not isinstance(value, list) or not all(isinstance(e, str) for e in value):
        raise _invalid("events")
    unknown = sorted(set(value) - APP_EVENTS - GITHUB_EVENTS - {"*"})
    if unknown:
        raise _invalid("events", message=f"Unknown events: {', '.join(unknown)}")
    return list(dict.fromkeys(value))


def _apply_config(hook: Hook, cfg: Any, *, replace: bool) -> None:
    """``replace``: the whole config (the secret goes unless given again, as the description
    says for PATCH /hooks/{id}); else only the given keys (PATCH .../config)."""
    if not isinstance(cfg, dict):
        raise _invalid("config")
    if "url" in cfg or replace:
        url = cfg.get("url")
        if not isinstance(url, str) or not url:
            raise _invalid("url", "custom", "url is missing")
        hook.url = url
    if "content_type" in cfg or replace:
        ctype = cfg.get("content_type", "form")
        if ctype not in ("json", "form"):
            raise _invalid("content_type")
        hook.content_type = ctype
    if "secret" in cfg or replace:
        hook.secret = cfg.get("secret") or None
    if "insecure_ssl" in cfg or replace:
        hook.insecure_ssl = "1" if str(cfg.get("insecure_ssl", "0")) == "1" else "0"


def _render(ctx: Ctx, hook: Hook) -> dict[str, Any]:
    return ctx.service.repo_hooks.render(ctx.render, hook)


async def _create(ctx: Ctx, scope: Scope) -> ApiResponse:
    owner, target = _target(ctx, scope, write=True)
    body = await ctx.json()
    name = body.get("name", "web" if scope == "repository" else None)
    if name != "web":
        raise _invalid("name", message="Name must be \"web\"")
    hook = Hook(0, scope, owner, target, "")
    _apply_config(hook, body.get("config"), replace=True)
    hook.events = _events(body.get("events", ["push"]))
    hook.active = bool(body.get("active", True))
    from mockyard_emulators.ghes.repohooks import WebhookConfig

    created = ctx.service.repo_hooks.create(scope, owner, target, WebhookConfig(
        url=hook.url, content_type=hook.content_type,  # type: ignore[arg-type]
        secret=hook.secret, insecure_ssl=hook.insecure_ssl,  # type: ignore[arg-type]
        events=hook.events, active=hook.active), ctx.identity)
    ctx.service.webhooks.ping_hook(created, ctx.identity)
    out = _render(ctx, created)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


async def _update(ctx: Ctx, scope: Scope) -> ApiResponse:
    hook = _hook(ctx, scope, write=True)
    body = await ctx.json(required=False)
    if "config" in body:
        _apply_config(hook, body["config"], replace=True)
    if "events" in body:
        hook.events = _events(body["events"])
    if scope == "repository":
        for key, add in (("add_events", True), ("remove_events", False)):
            if key in body:
                names = _events(body[key])
                hook.events = ([*hook.events, *[e for e in names if e not in hook.events]]
                               if add else [e for e in hook.events if e not in names])
    if "active" in body:
        hook.active = bool(body["active"])
    ctx.service.repo_hooks.changed(hook, ctx.identity)
    return ApiResponse(_render(ctx, hook))


async def _deliveries(ctx: Ctx, hook: Hook) -> ApiResponse:
    items = sorted((d for d in ctx.service.webhooks.deliveries.values()
                    if d.app_id is None and d.hook_id == hook.id),
                   key=lambda d: d.id, reverse=True)
    per_page, _ = ctx.page()
    cursor = ctx.query.get("cursor")
    if cursor:
        try:
            before = int(cursor)
        except ValueError:
            raise ApiError(400, "Invalid cursor") from None
        items = [d for d in items if d.id <= before]
    page, rest = items[:per_page], items[per_page:]
    link = None
    if rest:
        params = [(k, v) for k, v in ctx.request.query_params.multi_items() if k != "cursor"]
        url = f"{ctx.here}?{urlencode([*params, ('cursor', str(rest[0].id))])}"
        link = f'<{url}>; rel="next"'
    return ApiResponse([d.item() for d in page], link=link)


def _delivery(ctx: Ctx, hook: Hook) -> Delivery:
    d = ctx.service.webhooks.deliveries.get(ctx.int_param("delivery_id"))
    if d is None or d.app_id is not None or d.hook_id != hook.id:
        raise not_found()
    return d


def _register(scope: Scope, base: str, prefix: str, noun: str) -> None:
    """The same operations for ``orgs/...`` and ``repos/...``."""

    async def list_hooks(ctx: Ctx) -> ApiResponse:
        _, target = _target(ctx, scope, write=False)
        page, link = ctx.paginate(ctx.service.repo_hooks.of(scope, target))
        return ApiResponse([_render(ctx, h) for h in page], link=link)

    async def create(ctx: Ctx) -> ApiResponse:
        return await _create(ctx, scope)

    async def get(ctx: Ctx) -> ApiResponse:
        return ApiResponse(_render(ctx, _hook(ctx, scope, write=False)))

    async def update(ctx: Ctx) -> ApiResponse:
        return await _update(ctx, scope)

    async def delete(ctx: Ctx) -> ApiResponse:
        hook = _hook(ctx, scope, write=True)
        ctx.service.repo_hooks.delete(hook, ctx.identity)
        return ApiResponse(status=204)

    async def get_config(ctx: Ctx) -> ApiResponse:
        return ApiResponse(_hook(ctx, scope, write=False).config())

    async def update_config(ctx: Ctx) -> ApiResponse:
        hook = _hook(ctx, scope, write=True)
        _apply_config(hook, await ctx.json(required=False), replace=False)
        ctx.service.repo_hooks.changed(hook, ctx.identity)
        return ApiResponse(hook.config())

    async def ping(ctx: Ctx) -> ApiResponse:
        hook = _hook(ctx, scope, write=True)
        ctx.service.webhooks.ping_hook(hook, ctx.identity)
        return ApiResponse(status=204)

    async def list_deliveries(ctx: Ctx) -> ApiResponse:
        return await _deliveries(ctx, _hook(ctx, scope, write=False))

    async def get_delivery(ctx: Ctx) -> ApiResponse:
        return ApiResponse(_delivery(ctx, _hook(ctx, scope, write=False)).full())

    async def redeliver(ctx: Ctx) -> ApiResponse:
        hook = _hook(ctx, scope, write=True)
        d = _delivery(ctx, hook)
        if ctx.service.webhooks.redeliver(d.id) is None:
            raise ApiError(422, "Validation Failed", errors=[
                {"resource": "Hook", "code": "custom", "message": "The webhook is not active."}])
        return ApiResponse({}, status=202)

    h = base + "/{hook_id}"
    routes.op("GET", base, f"{prefix}/list-webhooks")(list_hooks)
    routes.op("POST", base, f"{prefix}/create-webhook")(create)
    routes.op("GET", h, f"{prefix}/get-webhook")(get)
    routes.op("PATCH", h, f"{prefix}/update-webhook")(update)
    routes.op("DELETE", h, f"{prefix}/delete-webhook")(delete)
    routes.op("GET", h + "/config", f"{prefix}/get-webhook-config-for-{noun}")(get_config)
    routes.op("PATCH", h + "/config", f"{prefix}/update-webhook-config-for-{noun}")(
        update_config)
    routes.op("POST", h + "/pings", f"{prefix}/ping-webhook")(ping)
    routes.op("GET", h + "/deliveries", f"{prefix}/list-webhook-deliveries")(list_deliveries)
    routes.op("GET", h + "/deliveries/{delivery_id}", f"{prefix}/get-webhook-delivery")(
        get_delivery)
    routes.op("POST", h + "/deliveries/{delivery_id}/attempts",
              f"{prefix}/redeliver-webhook-delivery")(redeliver)


_register("organization", ORG, "orgs", "org")
_register("repository", REPO, "repos", "repo")
