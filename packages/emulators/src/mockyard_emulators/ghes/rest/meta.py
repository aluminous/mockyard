"""API root, ``/meta``, ``/rate_limit``, users and organizations."""

from __future__ import annotations

from typing import Any

from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found
from mockyard_emulators.ghes.rest.registry import RouteTable

routes = RouteTable()

_ROOT_PATHS = {
    "current_user_url": "/user",
    "current_user_authorizations_html_url": "WEB/settings/connections/applications{/client_id}",
    "authorizations_url": "/authorizations",
    "code_search_url": "/search/code?q={query}{&page,per_page,sort,order}",
    "commit_search_url": "/search/commits?q={query}{&page,per_page,sort,order}",
    "emails_url": "/user/emails",
    "emojis_url": "/emojis",
    "events_url": "/events",
    "feeds_url": "/feeds",
    "followers_url": "/user/followers",
    "following_url": "/user/following{/target}",
    "gists_url": "/gists{/gist_id}",
    "hub_url": "/hub",
    "issue_search_url": "/search/issues?q={query}{&page,per_page,sort,order}",
    "issues_url": "/issues",
    "keys_url": "/user/keys",
    "label_search_url": "/search/labels?q={query}&repository_id={repository_id}{&page,per_page}",
    "notifications_url": "/notifications",
    "organization_url": "/orgs/{org}",
    "organization_repositories_url": "/orgs/{org}/repos{?type,page,per_page,sort}",
    "organization_teams_url": "/orgs/{org}/teams",
    "public_gists_url": "/gists/public",
    "rate_limit_url": "/rate_limit",
    "repository_url": "/repos/{owner}/{repo}",
    "repository_search_url": "/search/repositories?q={query}{&page,per_page,sort,order}",
    "current_user_repositories_url": "/user/repos{?type,page,per_page,sort}",
    "starred_url": "/user/starred{/owner}{/repo}",
    "starred_gists_url": "/gists/starred",
    "topic_search_url": "/search/topics?q={query}{&page,per_page}",
    "user_url": "/users/{user}",
    "user_organizations_url": "/user/orgs",
    "user_repositories_url": "/users/{user}/repos{?type,page,per_page,sort}",
    "user_search_url": "/search/users?q={query}{&page,per_page,sort,order}",
}


@routes.op("GET", "/", "meta/root")
async def root(ctx: Ctx) -> ApiResponse:
    out: dict[str, Any] = {}
    for key, path in _ROOT_PATHS.items():
        if path.startswith("WEB"):
            out[key] = ctx.urls.web + path[3:]
        else:
            out[key] = ctx.urls.api + path
    return ApiResponse(out)


@routes.op("GET", "/meta", "meta/get")
async def meta(ctx: Ctx) -> ApiResponse:
    return ApiResponse(
        {
            "verifiable_password_authentication": True,
            "installed_version": ctx.service.config.version,
        }
    )


@routes.op("GET", "/rate_limit", "rate-limit/get")
async def rate_limit(ctx: Ctx) -> ApiResponse:
    if ctx.rate is None:
        raise not_found("Rate limiting is not enabled.")
    core = ctx.rate.as_dict()

    def other(limit: int) -> dict[str, int]:
        return {"limit": limit, "used": 0, "remaining": limit, "reset": core["reset"]}

    return ApiResponse(
        {
            "resources": {
                "core": core,
                "search": other(30),
                "graphql": other(core["limit"]),
                "integration_manifest": other(5000),
                "code_search": other(10),
            },
            "rate": core,
        }
    )


@routes.op("GET", "/user", "users/get-authenticated")
async def authenticated_user(ctx: Ctx) -> ApiResponse:
    identity = ctx.require_auth()
    acct = ctx.service.account(identity.login or "")
    if acct is None:
        raise ApiError(401, "Requires authentication")
    return ApiResponse(ctx.render.private_user(acct))


@routes.op("GET", "/users/{username}", "users/get-by-username")
async def user(ctx: Ctx) -> ApiResponse:
    acct = ctx.service.account(ctx.params["username"])
    if acct is None:
        raise not_found()
    return ApiResponse(ctx.render.public_user(acct))


@routes.op("GET", "/orgs/{org}", "orgs/get")
async def org(ctx: Ctx) -> ApiResponse:
    acct = ctx.service.account(ctx.params["org"])
    if acct is None or acct.type != "Organization":
        raise not_found()
    return ApiResponse(ctx.render.organization_full(acct))
