"""Releases: list, get (by id, latest, by tag), create, update, delete, generate notes."""

from __future__ import annotations

from mockyard_emulators.ghes.releases import Release, render_release
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found, service_error
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()


def _drafts(ctx: Ctx, repo: RepoMeta) -> bool:
    """Drafts are visible to callers with push access only."""
    return ctx.identity.authenticated and ctx.service.can_write(repo, ctx.identity, "contents")


def _release(ctx: Ctx, repo: RepoMeta) -> Release:
    rel = ctx.service.releases.get(repo, ctx.int_param("release_id"))
    if rel is None or (rel.draft and not _drafts(ctx, repo)):
        raise not_found()
    return rel


@routes.op("GET", "/repos/{owner}/{repo}/releases", "repos/list-releases")
async def list_releases(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    rels = ctx.service.releases.for_repo(repo, drafts=_drafts(ctx, repo))
    page, link = ctx.paginate(rels)
    return ApiResponse([render_release(ctx.render, repo, r) for r in page], link=link)


@routes.op("POST", "/repos/{owner}/{repo}/releases", "repos/create-release")
async def create_release(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    body = await ctx.json()
    if await ctx.service.store.git(repo).is_empty():
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "Release", "code": "custom", "field": "target_commitish",
             "message": "Repository is empty."}])
    try:
        rel = await ctx.service.releases.create(repo, ctx.identity, body, ctx.request_id,
                                                ctx.urls.repo_web(repo))
    except ServiceError as exc:
        raise service_error(exc) from None
    out = render_release(ctx.render, repo, rel)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("POST", "/repos/{owner}/{repo}/releases/generate-notes",
           "repos/generate-release-notes")
async def generate_notes(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    body = await ctx.json()
    tag = body.get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "Release", "code": "missing_field", "field": "tag_name"}])
    previous = body.get("previous_tag_name")
    svc = ctx.service.releases
    try:
        sha = await svc.target(repo, tag, body.get("target_commitish") or repo.default_branch)
        name, text = await svc.notes(repo, tag, sha, previous if previous else None,
                                     ctx.urls.repo_web(repo))
    except ServiceError as exc:
        if exc.status == 422:  # an unknown target: the description lists 404 only
            raise not_found() from None
        raise service_error(exc) from None
    return ApiResponse({"name": name, "body": text})


@routes.op("GET", "/repos/{owner}/{repo}/releases/latest", "repos/get-latest-release")
async def latest_release(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    rel = ctx.service.releases.latest(repo)
    if rel is None:
        raise not_found()
    return ApiResponse(render_release(ctx.render, repo, rel))


@routes.op("GET", "/repos/{owner}/{repo}/releases/tags/{tag}", "repos/get-release-by-tag")
async def release_by_tag(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    rel = ctx.service.releases.by_tag(repo, ctx.params["tag"])
    if rel is None:
        raise not_found()
    return ApiResponse(render_release(ctx.render, repo, rel))


@routes.op("GET", "/repos/{owner}/{repo}/releases/{release_id}", "repos/get-release")
async def get_release(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    return ApiResponse(render_release(ctx.render, repo, _release(ctx, repo)))


@routes.op("PATCH", "/repos/{owner}/{repo}/releases/{release_id}", "repos/update-release")
async def update_release(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    rel = _release(ctx, repo)
    body = await ctx.json(required=False)
    try:
        await ctx.service.releases.update(repo, rel, ctx.identity, body, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_release(ctx.render, repo, rel))


@routes.op("DELETE", "/repos/{owner}/{repo}/releases/{release_id}", "repos/delete-release")
async def delete_release(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    rel = _release(ctx, repo)
    await ctx.service.releases.delete(repo, rel, ctx.identity, ctx.request_id)
    return ApiResponse(status=204)
