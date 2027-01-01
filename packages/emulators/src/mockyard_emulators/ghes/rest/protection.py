"""Classic branch protection endpoints (``/repos/{o}/{r}/branches/{branch}/protection...``).

Writes need a repository admin (:meth:`ProtectionService.is_admin`) or a site admin; reads
too (assumed: GitHub answers 404 or 403 to others); installations need ``administration``
(``read`` for GETs, ``write`` otherwise). Settings are stored per exact branch name; the
branch must exist to be protected (404 ``Branch not found``).
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from mockyard_emulators.ghes.protection import (
    Actors,
    BranchProtection,
    RequiredCheck,
    Reviews,
    StatusChecks,
    text,
)
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, invalid_request, not_found
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.rest.render import q

routes = RouteTable()

P = "/repos/{owner}/{repo}/branches/{branch}/protection"


# ------------------------------------------------------------------------------ helpers


def _repo(ctx: Ctx, *, write: bool) -> RepoMeta:
    repo = ctx.repo()
    ident = ctx.identity
    if ident.kind == "installation":
        levels = ("write", "admin") if write else ("read", "write", "admin")
        if not (ctx.service.apps.identity_covers(ident, repo)
                and ident.permission("administration") in levels):
            raise ApiError(403, "Resource not accessible by integration")
        return repo
    if not ident.authenticated:
        raise ApiError(401, "Requires authentication")
    if not (ident.site_admin or ctx.service.protection.is_admin(repo, ident)):
        raise ApiError(403, text("admin_required"))
    return repo


async def _branch_exists(ctx: Ctx, repo: RepoMeta, branch: str) -> None:
    if await ctx.service.store.git(repo).ref_sha(f"refs/heads/{branch}") is None:
        raise not_found("Branch not found")


def _get(ctx: Ctx, repo: RepoMeta) -> tuple[str, BranchProtection]:
    branch = ctx.params["branch"]
    p = ctx.service.protection.get(repo, branch)
    if p is None:
        raise not_found(text("not_protected"))
    return branch, p


def _simple(errors: list[str]) -> ApiError:
    """422 ``validation-error-simple`` (``errors`` are strings)."""
    return ApiError(422, "Validation Failed", errors=errors)  # type: ignore[arg-type]


def _url(ctx: Ctx, repo: RepoMeta, branch: str) -> str:
    return f"{ctx.urls.repo_api(repo)}/branches/{q(branch)}/protection"


def _check_actors(ctx: Ctx, repo: RepoMeta, a: Actors | None, what: str) -> None:
    if a is None:
        return
    if a.teams:
        raise _simple([text("no_teams", teams=", ".join(a.teams))])
    owner = ctx.service.account(repo.owner)
    if (a.users or what == "restrictions") and (owner is None or owner.type != "Organization"):
        raise _simple([text("user_restrictions")])
    users = [u for u in a.users if ctx.service.account(u) is None]
    if users:
        raise _simple([text("unknown_actor", kind="Users", names=", ".join(users))])
    slugs = {app.slug for app in ctx.service.apps.apps.values()}
    apps = [s for s in a.apps if s not in slugs]
    if apps:
        raise _simple([text("unknown_actor", kind="Apps", names=", ".join(apps))])


def _parse(ctx: Ctx, repo: RepoMeta, body: dict[str, Any]) -> BranchProtection:
    for key in ("required_status_checks", "enforce_admins", "required_pull_request_reviews",
                "restrictions"):
        if key not in body:
            raise invalid_request(f'"{key}" wasn\'t supplied.')
    checks = body.get("required_status_checks")
    if isinstance(checks, dict):
        for key in ("strict", "contexts"):
            if key not in checks:
                raise invalid_request(f'"{key}" wasn\'t supplied.')
    raw = {k: v for k, v in body.items() if v is not None}
    try:
        p = BranchProtection.model_validate(raw)
    except ValidationError as exc:
        raise _simple([f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
                       for e in exc.errors()]) from None
    _check_actors(ctx, repo, p.restrictions, "restrictions")
    if p.required_pull_request_reviews is not None:
        _check_actors(ctx, repo, p.required_pull_request_reviews.dismissal_restrictions,
                      "dismissal")
        _check_actors(ctx, repo, p.required_pull_request_reviews.bypass_pull_request_allowances,
                      "bypass")
    return p


def _users(ctx: Ctx, logins: list[str]) -> list[dict[str, Any]]:
    out = []
    for login in logins:
        acct = ctx.service.account(login)
        if acct is not None:
            out.append(ctx.render.simple_user(acct))
    return out


def _apps(ctx: Ctx, slugs: list[str]) -> list[dict[str, Any]]:
    by_slug = {app.slug: app for app in ctx.service.apps.apps.values()}
    return [ctx.render.integration(by_slug[s]) for s in slugs if s in by_slug]


def render_checks(ctx: Ctx, repo: RepoMeta, branch: str, c: StatusChecks) -> dict[str, Any]:
    """``status-check-policy``."""
    url = f"{_url(ctx, repo, branch)}/required_status_checks"
    req = c.required()
    return {"url": url, "strict": c.strict, "contexts": [x for x, _ in req],
            "contexts_url": f"{url}/contexts",
            "checks": [{"context": x, "app_id": a} for x, a in req]}


def render_restrictions(ctx: Ctx, repo: RepoMeta, branch: str, a: Actors) -> dict[str, Any]:
    url = f"{_url(ctx, repo, branch)}/restrictions"
    return {"url": url, "users_url": f"{url}/users", "teams_url": f"{url}/teams",
            "apps_url": f"{url}/apps", "users": _users(ctx, a.users), "teams": [],
            "apps": _apps(ctx, a.apps)}


def render_reviews(ctx: Ctx, repo: RepoMeta, branch: str, r: Reviews) -> dict[str, Any]:
    base = _url(ctx, repo, branch)
    out: dict[str, Any] = {
        "url": f"{base}/required_pull_request_reviews",
        "dismiss_stale_reviews": r.dismiss_stale_reviews,
        "require_code_owner_reviews": r.require_code_owner_reviews,
        "required_approving_review_count": r.required_approving_review_count,
        "require_last_push_approval": r.require_last_push_approval,
    }
    if r.dismissal_restrictions is not None:
        url = f"{base}/dismissal_restrictions"
        out["dismissal_restrictions"] = {
            "url": url, "users_url": f"{url}/users", "teams_url": f"{url}/teams",
            "users": _users(ctx, r.dismissal_restrictions.users), "teams": [],
            "apps": _apps(ctx, r.dismissal_restrictions.apps)}
    if r.bypass_pull_request_allowances is not None:
        out["bypass_pull_request_allowances"] = {
            "users": _users(ctx, r.bypass_pull_request_allowances.users), "teams": [],
            "apps": _apps(ctx, r.bypass_pull_request_allowances.apps)}
    return out


def render(ctx: Ctx, repo: RepoMeta, branch: str, p: BranchProtection) -> dict[str, Any]:
    """``branch-protection`` / ``protected-branch``: sections that are off are left out."""
    url = _url(ctx, repo, branch)
    out: dict[str, Any] = {"url": url}
    if p.required_status_checks is not None:
        out["required_status_checks"] = render_checks(ctx, repo, branch,
                                                      p.required_status_checks)
    if p.required_pull_request_reviews is not None:
        out["required_pull_request_reviews"] = render_reviews(
            ctx, repo, branch, p.required_pull_request_reviews)
    if p.restrictions is not None:
        out["restrictions"] = render_restrictions(ctx, repo, branch, p.restrictions)
    out["required_signatures"] = {"url": f"{url}/required_signatures",
                                  "enabled": p.required_signatures}
    out["enforce_admins"] = {"url": f"{url}/enforce_admins", "enabled": bool(p.enforce_admins)}
    for key in ("required_linear_history", "allow_force_pushes", "allow_deletions",
                "block_creations", "required_conversation_resolution", "lock_branch",
                "allow_fork_syncing"):
        out[key] = {"enabled": bool(getattr(p, key))}
    return out


async def _save(ctx: Ctx, repo: RepoMeta, branch: str, p: BranchProtection | None) -> None:
    await ctx.service.protection.put(repo, branch, p, ctx.identity, ctx.request_id)


def _names(body: Any, key: str) -> list[str]:
    """``["a"]`` or ``{"<key>": ["a"]}`` (both forms the description allows)."""
    items = body.get(key) if isinstance(body, dict) else body
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise invalid_request(f'"{key}" wasn\'t supplied.')
    return items


async def _list_body(ctx: Ctx) -> Any:
    import json

    raw = await ctx.request.body()
    try:
        return json.loads(raw) if raw.strip() else None
    except ValueError:
        raise ApiError(400, "Problems parsing JSON") from None


# ---------------------------------------------------------------------- whole object


@routes.op("GET", P, "repos/get-branch-protection")
async def get_protection(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=False)
    branch, p = _get(ctx, repo)
    out = render(ctx, repo, branch, p)
    out["name"] = branch
    out["protection_url"] = _url(ctx, repo, branch)
    out["enabled"] = True
    return ApiResponse(out)


@routes.op("PUT", P, "repos/update-branch-protection")
async def put_protection(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch = ctx.params["branch"]
    await _branch_exists(ctx, repo, branch)
    p = _parse(ctx, repo, await ctx.json())
    await _save(ctx, repo, branch, p)
    return ApiResponse(render(ctx, repo, branch, p))


@routes.op("DELETE", P, "repos/delete-branch-protection")
async def delete_protection(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, _ = _get(ctx, repo)
    await _save(ctx, repo, branch, None)
    return ApiResponse(status=204)


# ---------------------------------------------------------------------- status checks


def _checks(ctx: Ctx, repo: RepoMeta) -> tuple[str, BranchProtection, StatusChecks]:
    branch, p = _get(ctx, repo)
    if p.required_status_checks is None:
        raise not_found(text("checks_off"))
    return branch, p, p.required_status_checks


@routes.op("GET", P + "/required_status_checks", "repos/get-status-checks-protection")
async def get_checks(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=False)
    branch, _, c = _checks(ctx, repo)
    return ApiResponse(render_checks(ctx, repo, branch, c))


@routes.op("PATCH", P + "/required_status_checks", "repos/update-status-check-protection")
async def patch_checks(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p, c = _checks(ctx, repo)
    body = await ctx.json(required=False)
    data = c.model_dump()
    if "strict" in body:
        data["strict"] = bool(body["strict"])
    if "contexts" in body:
        data["contexts"], data["checks"] = body["contexts"], []
    if "checks" in body:
        data["checks"] = body["checks"]
        data["contexts"] = [x.get("context") for x in body["checks"] if isinstance(x, dict)]
    try:
        new = StatusChecks.model_validate(data)
    except ValidationError as exc:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "ProtectedBranch", "field": ".".join(map(str, e["loc"])),
             "code": "invalid", "message": e["msg"]} for e in exc.errors()]) from None
    p = p.model_copy(update={"required_status_checks": new})
    await _save(ctx, repo, branch, p)
    return ApiResponse(render_checks(ctx, repo, branch, new))


@routes.op("DELETE", P + "/required_status_checks", "repos/remove-status-check-protection")
async def delete_checks(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p = _get(ctx, repo)
    await _save(ctx, repo, branch, p.model_copy(update={"required_status_checks": None}))
    return ApiResponse(status=204)


@routes.op("GET", P + "/required_status_checks/contexts", "repos/get-all-status-check-contexts")
async def get_contexts(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=False)
    _, _, c = _checks(ctx, repo)
    return ApiResponse([x for x, _ in c.required()])


async def _set_contexts(ctx: Ctx, how: str) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p, c = _checks(ctx, repo)
    names = _names(await _list_body(ctx), "contexts")
    req = c.required()
    if how == "set":
        checks = [RequiredCheck(context=n) for n in names]
    elif how == "add":
        checks = [RequiredCheck(context=x, app_id=a) for x, a in req]
        checks += [RequiredCheck(context=n) for n in names if n not in {x for x, _ in req}]
    else:
        checks = [RequiredCheck(context=x, app_id=a) for x, a in req if x not in names]
    new = StatusChecks(strict=c.strict, contexts=[x.context for x in checks], checks=checks)
    await _save(ctx, repo, branch, p.model_copy(update={"required_status_checks": new}))
    return ApiResponse([x for x, _ in new.required()])


@routes.op("POST", P + "/required_status_checks/contexts", "repos/add-status-check-contexts")
async def add_contexts(ctx: Ctx) -> ApiResponse:
    return await _set_contexts(ctx, "add")


@routes.op("PUT", P + "/required_status_checks/contexts", "repos/set-status-check-contexts")
async def set_contexts(ctx: Ctx) -> ApiResponse:
    return await _set_contexts(ctx, "set")


@routes.op("DELETE", P + "/required_status_checks/contexts",
           "repos/remove-status-check-contexts")
async def remove_contexts(ctx: Ctx) -> ApiResponse:
    return await _set_contexts(ctx, "remove")


# ---------------------------------------------------------------------------- reviews


@routes.op("GET", P + "/required_pull_request_reviews",
           "repos/get-pull-request-review-protection")
async def get_reviews(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=False)
    branch, p = _get(ctx, repo)
    if p.required_pull_request_reviews is None:
        raise not_found(text("reviews_off"))
    return ApiResponse(render_reviews(ctx, repo, branch, p.required_pull_request_reviews))


@routes.op("PATCH", P + "/required_pull_request_reviews",
           "repos/update-pull-request-review-protection")
async def patch_reviews(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p = _get(ctx, repo)
    body = await ctx.json(required=False)
    current = p.required_pull_request_reviews or Reviews()
    data = {**current.model_dump(), **{k: v for k, v in body.items()}}
    try:
        new = Reviews.model_validate(data)
    except ValidationError as exc:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "ProtectedBranch", "field": ".".join(map(str, e["loc"])),
             "code": "invalid", "message": e["msg"]} for e in exc.errors()]) from None
    _check_actors(ctx, repo, new.dismissal_restrictions, "dismissal")
    _check_actors(ctx, repo, new.bypass_pull_request_allowances, "bypass")
    await _save(ctx, repo, branch, p.model_copy(update={"required_pull_request_reviews": new}))
    return ApiResponse(render_reviews(ctx, repo, branch, new))


@routes.op("DELETE", P + "/required_pull_request_reviews",
           "repos/delete-pull-request-review-protection")
async def delete_reviews(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p = _get(ctx, repo)
    if p.required_pull_request_reviews is None:
        raise not_found(text("reviews_off"))
    await _save(ctx, repo, branch, p.model_copy(update={"required_pull_request_reviews": None}))
    return ApiResponse(status=204)


# --------------------------------------------------------- enforce admins, signatures


def _flag(ctx: Ctx, repo: RepoMeta, branch: str, p: BranchProtection, key: str) -> dict:
    return {"url": f"{_url(ctx, repo, branch)}/{key}", "enabled": bool(getattr(p, key))}


async def _toggle(ctx: Ctx, key: str, value: bool | None) -> ApiResponse:
    repo = _repo(ctx, write=value is not None)
    branch, p = _get(ctx, repo)
    if value is None:
        return ApiResponse(_flag(ctx, repo, branch, p, key))
    if not value and key == "required_signatures" and not p.required_signatures:
        raise not_found(text("signatures_off"))
    p = p.model_copy(update={key: value})
    await _save(ctx, repo, branch, p)
    if not value:
        return ApiResponse(status=204)
    return ApiResponse(_flag(ctx, repo, branch, p, key))


@routes.op("GET", P + "/enforce_admins", "repos/get-admin-branch-protection")
async def get_admins(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "enforce_admins", None)


@routes.op("POST", P + "/enforce_admins", "repos/set-admin-branch-protection")
async def set_admins(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "enforce_admins", True)


@routes.op("DELETE", P + "/enforce_admins", "repos/delete-admin-branch-protection")
async def delete_admins(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "enforce_admins", False)


@routes.op("GET", P + "/required_signatures", "repos/get-commit-signature-protection")
async def get_signatures(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "required_signatures", None)


@routes.op("POST", P + "/required_signatures", "repos/create-commit-signature-protection")
async def set_signatures(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "required_signatures", True)


@routes.op("DELETE", P + "/required_signatures", "repos/delete-commit-signature-protection")
async def delete_signatures(ctx: Ctx) -> ApiResponse:
    return await _toggle(ctx, "required_signatures", False)


# ----------------------------------------------------------------------- restrictions


def _restrictions(ctx: Ctx, repo: RepoMeta) -> tuple[str, BranchProtection, Actors]:
    branch, p = _get(ctx, repo)
    if p.restrictions is None:
        raise not_found(text("restrictions_off"))
    return branch, p, p.restrictions


@routes.op("GET", P + "/restrictions", "repos/get-access-restrictions")
async def get_restrictions(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=False)
    branch, _, a = _restrictions(ctx, repo)
    return ApiResponse(render_restrictions(ctx, repo, branch, a))


@routes.op("DELETE", P + "/restrictions", "repos/delete-access-restrictions")
async def delete_restrictions(ctx: Ctx) -> ApiResponse:
    repo = _repo(ctx, write=True)
    branch, p, _ = _restrictions(ctx, repo)
    await _save(ctx, repo, branch, p.model_copy(update={"restrictions": None}))
    return ApiResponse(status=204)


async def _actors(ctx: Ctx, kind: str, how: str | None) -> ApiResponse:
    repo = _repo(ctx, write=how is not None)
    branch, p, a = _restrictions(ctx, repo)
    current = list(getattr(a, kind))
    if how is not None:
        names = _names(await _list_body(ctx), kind)
        if how == "set":
            current = list(dict.fromkeys(names))
        elif how == "add":
            current += [n for n in names if n not in current]
        else:
            current = [n for n in current if n not in names]
        new = a.model_copy(update={kind: current})
        _check_actors(ctx, repo, new, "restrictions")
        await _save(ctx, repo, branch, p.model_copy(update={"restrictions": new}))
    return ApiResponse(_users(ctx, current) if kind == "users" else _apps(ctx, current))


for _kind in ("users", "apps"):
    _single = _kind[:-1]

    def _make(kind: str, how: str | None) -> Any:
        async def handler(ctx: Ctx) -> ApiResponse:
            return await _actors(ctx, kind, how)

        return handler

    _path = f"{P}/restrictions/{_kind}"
    _noun = "users" if _kind == "users" else "apps"
    routes.op("GET", _path, f"repos/get-{_noun}-with-access-to-protected-branch")(
        _make(_kind, None))
    routes.op("POST", _path, f"repos/add-{_single}-access-restrictions")(_make(_kind, "add"))
    routes.op("PUT", _path, f"repos/set-{_single}-access-restrictions")(_make(_kind, "set"))
    routes.op("DELETE", _path, f"repos/remove-{_single}-access-restrictions")(
        _make(_kind, "remove"))
