"""GitHub Apps: the app (JWT), installations, installation tokens, the app webhook."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from mockyard_emulators.ghes.apps import AppState
from mockyard_emulators.ghes.config import AppInstallation
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found, service_error
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _installation(ctx: Ctx, app: AppState) -> AppInstallation:
    inst = app.installations.get(ctx.int_param("installation_id"))
    if inst is None:
        raise not_found()
    return inst


def _for_account(ctx: Ctx, app: AppState, login: str) -> AppInstallation:
    for inst in app.installations.values():
        if inst.account.lower() == login.lower():
            return inst
    raise not_found()


@routes.op("GET", "/app", "apps/get-authenticated")
async def get_app(ctx: Ctx) -> ApiResponse:
    return ApiResponse(ctx.render.integration(ctx.require_app()))


@routes.op("GET", "/apps/{app_slug}", "apps/get-by-slug")
async def get_by_slug(ctx: Ctx) -> ApiResponse:
    for app in ctx.service.apps.apps.values():
        if app.slug == ctx.params["app_slug"]:
            return ApiResponse(ctx.render.integration(app))
    raise not_found()


@routes.op("GET", "/app/installations", "apps/list-installations")
async def list_installations(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    items = [ctx.render.installation(app, i) for _, i in sorted(app.installations.items())]
    page, link = ctx.paginate(items)
    return ApiResponse(page, link=link)


@routes.op("GET", "/app/installations/{installation_id}", "apps/get-installation")
async def get_installation(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    return ApiResponse(ctx.render.installation(app, _installation(ctx, app)))


@routes.op("POST", "/app/installations/{installation_id}/access_tokens",
           "apps/create-installation-access-token")
async def create_token(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    inst = _installation(ctx, app)
    body = await ctx.json(required=False)
    try:
        token, selected = ctx.service.apps.mint(app, inst, body)
    except ServiceError as exc:
        raise service_error(exc) from None
    out: dict[str, Any] = {
        "token": token.token,
        "expires_at": _iso(token.expires_at),
        "permissions": dict(token.permissions),
        "repository_selection": "selected" if selected is not None
        else inst.repository_selection,
    }
    if selected is not None:
        out["repositories"] = [ctx.render.full_repository(r, ctx.identity) for r in selected]
    ctx.service.sink.emit(
        "ghes.app.token_created",
        {"app_id": app.id, "installation_id": inst.id, "expires_at": out["expires_at"],
         "repository_ids": sorted(token.repository_ids) if token.repository_ids else None,
         "permissions": out["permissions"], "token": token.token},
        correlation=ctx.request_id,
    )
    return ApiResponse(out, status=201)


@routes.op("GET", "/orgs/{org}/installation", "apps/get-org-installation")
async def org_installation(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    return ApiResponse(ctx.render.installation(app, _for_account(ctx, app, ctx.params["org"])))


@routes.op("GET", "/users/{username}/installation", "apps/get-user-installation")
async def user_installation(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    return ApiResponse(
        ctx.render.installation(app, _for_account(ctx, app, ctx.params["username"]))
    )


@routes.op("GET", "/repos/{owner}/{repo}/installation", "apps/get-repo-installation")
async def repo_installation(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    repo = ctx.service.store.get(ctx.params["owner"], ctx.params["repo"])
    if repo is None:
        raise not_found()
    for inst in app.installations.values():
        if ctx.service.apps.covers(inst, repo):
            return ApiResponse(ctx.render.installation(app, inst))
    raise not_found()


@routes.op("GET", "/installation/repositories", "apps/list-repos-accessible-to-installation")
async def installation_repos(ctx: Ctx) -> ApiResponse:
    identity = ctx.require_installation()
    found = ctx.service.apps.installation(identity.installation_id or 0)
    if found is None:
        raise not_found()
    _, inst = found
    repos = [r for r in ctx.service.apps.installation_repos(inst)
             if identity.repository_ids is None or r.id in identity.repository_ids]
    page, link = ctx.paginate(repos)
    return ApiResponse(
        {
            "total_count": len(repos),
            "repositories": [ctx.render.full_repository(r, identity) for r in page],
            "repository_selection": "selected" if identity.repository_ids is not None
            else inst.repository_selection,
        },
        link=link,
    )


@routes.op("DELETE", "/installation/token", "apps/revoke-installation-access-token")
async def revoke_token(ctx: Ctx) -> ApiResponse:
    identity = ctx.require_installation()
    assert identity.token is not None
    ctx.service.apps.revoke(identity.token)
    ctx.service.sink.emit("ghes.app.token_revoked",
                          {"installation_id": identity.installation_id,
                           "token": identity.token}, correlation=ctx.request_id)
    return ApiResponse(status=204)


# --------------------------------------------------------------------------- webhook


@routes.op("GET", "/app/hook/config", "apps/get-webhook-config-for-app")
async def get_hook_config(ctx: Ctx) -> ApiResponse:
    return ApiResponse(ctx.service.webhooks.hook_config(ctx.require_app()))


@routes.op("PATCH", "/app/hook/config", "apps/update-webhook-config-for-app")
async def update_hook_config(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    body = await ctx.json(required=False)
    if "url" in body:
        app.hook_url = body["url"] or None
    if "secret" in body:
        app.hook_secret = body["secret"] or None
        if app.hook_secret:
            ctx.service.sink.register_secret(app.hook_secret)
    if body.get("content_type") in ("json", "form"):
        app.hook_content_type = body["content_type"]
    elif "content_type" in body:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "Hook", "field": "content_type", "code": "invalid"}])
    if "insecure_ssl" in body:
        app.hook_insecure_ssl = "1" if str(body["insecure_ssl"]) == "1" else "0"
    return ApiResponse(ctx.service.webhooks.hook_config(app))


@routes.op("GET", "/app/hook/deliveries", "apps/list-webhook-deliveries")
async def list_deliveries(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    items = sorted((d for d in ctx.service.webhooks.deliveries.values() if d.app_id == app.id),
                   key=lambda d: d.id, reverse=True)
    status = ctx.query.get("status")
    if status == "success":
        items = [d for d in items if d.ok]
    elif status == "failure":
        items = [d for d in items if not d.ok]
    elif status is not None:
        raise ApiError(422, "Validation Failed",
                       errors=[{"resource": "Delivery", "field": "status", "code": "invalid"}])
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


@routes.op("GET", "/app/hook/deliveries/{delivery_id}", "apps/get-webhook-delivery")
async def get_delivery(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    d = ctx.service.webhooks.deliveries.get(ctx.int_param("delivery_id"))
    if d is None or d.app_id != app.id:
        raise not_found()
    return ApiResponse(d.full())


@routes.op("POST", "/app/hook/deliveries/{delivery_id}/attempts",
           "apps/redeliver-webhook-delivery")
async def redeliver(ctx: Ctx) -> ApiResponse:
    app = ctx.require_app()
    d = ctx.service.webhooks.deliveries.get(ctx.int_param("delivery_id"))
    if d is None or d.app_id != app.id:
        raise not_found()
    if ctx.service.webhooks.redeliver(d.id) is None:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "Hook", "code": "custom", "message": "The webhook is not active."}])
    return ApiResponse({}, status=202)
