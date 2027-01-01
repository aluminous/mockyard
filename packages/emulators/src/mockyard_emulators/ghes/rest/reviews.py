"""Pull-request reviews (:mod:`mockyard_emulators.ghes.reviews`): list, create, get, update, submit,
dismiss, delete a pending review. Writes need ``pull_requests: write`` for installations."""

from __future__ import annotations

from mockyard_emulators.ghes.pulls import PullRequest
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest.core import (
    ApiError,
    ApiResponse,
    Ctx,
    invalid_request,
    not_found,
    service_error,
)
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.reviews import Review, render_review
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

R = "/repos/{owner}/{repo}/pulls/{pull_number}/reviews"
WRITE = ("pull_requests",)


def _pull(ctx: Ctx, repo: RepoMeta) -> PullRequest:
    pr = ctx.service.pulls.get(repo, ctx.int_param("pull_number"))
    if pr is None:
        raise not_found()
    return pr


def _review(ctx: Ctx, repo: RepoMeta, pr: PullRequest) -> Review:
    rv = ctx.service.reviews.get(repo, pr, ctx.int_param("review_id"))
    if rv is None or (rv.state == "PENDING"
                      and rv.user.lower() != (ctx.identity.login or "").lower()):
        raise not_found()
    return rv


def _own(ctx: Ctx, rv: Review) -> None:
    if rv.user.lower() != (ctx.identity.login or "").lower():
        raise ApiError(403, "Resource not accessible by personal access token"
                       if ctx.identity.kind != "installation"
                       else "Resource not accessible by integration")


@routes.op("GET", R, "pulls/list-reviews")
async def list_reviews(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    page, link = ctx.paginate(ctx.service.reviews.for_pull(repo, pr, ctx.identity))
    return ApiResponse([render_review(ctx.render, repo, rv) for rv in page], link=link)


@routes.op("POST", R, "pulls/create-review")
async def create_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=WRITE)
    pr = _pull(ctx, repo)
    body = await ctx.json(required=False)
    if body.get("comments"):
        raise ApiError(422, "Unprocessable Entity", errors=[  # type: ignore[list-item]
            "Review comments are not emulated by the Mockyard GHES emulator"])
    commit_id = body.get("commit_id")
    if commit_id is not None and (not isinstance(commit_id, str) or await ctx.service.store.git(
            repo).object_type(commit_id) != "commit"):
        raise ApiError(422, "Unprocessable Entity", errors=["Commit not found"])  # type: ignore[list-item]
    try:
        rv = await ctx.service.reviews.create(
            repo, pr, ctx.identity, body=body.get("body"), event=body.get("event") or None,
            commit_id=commit_id, request_id=ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_review(ctx.render, repo, rv))


@routes.op("GET", R + "/{review_id}", "pulls/get-review")
async def get_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    return ApiResponse(render_review(ctx.render, repo, _review(ctx, repo, pr)))


@routes.op("PUT", R + "/{review_id}", "pulls/update-review")
async def update_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=WRITE)
    pr = _pull(ctx, repo)
    rv = _review(ctx, repo, pr)
    _own(ctx, rv)
    body = await ctx.json()
    if not isinstance(body.get("body"), str):
        raise invalid_request('"body" wasn\'t supplied.')
    return ApiResponse(render_review(ctx.render, repo,
                                     ctx.service.reviews.update_body(rv, body["body"])))


@routes.op("DELETE", R + "/{review_id}", "pulls/delete-pending-review")
async def delete_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=WRITE)
    pr = _pull(ctx, repo)
    rv = _review(ctx, repo, pr)
    _own(ctx, rv)
    try:
        ctx.service.reviews.delete_pending(rv)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_review(ctx.render, repo, rv))


@routes.op("POST", R + "/{review_id}/events", "pulls/submit-review")
async def submit_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=WRITE)
    pr = _pull(ctx, repo)
    rv = _review(ctx, repo, pr)
    _own(ctx, rv)
    body = await ctx.json()
    if not isinstance(body.get("event"), str):
        raise invalid_request('"event" wasn\'t supplied.')
    try:
        await ctx.service.reviews.submit(repo, pr, rv, ctx.identity, event=body["event"],
                                         body=body.get("body"), request_id=ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_review(ctx.render, repo, rv))


@routes.op("PUT", R + "/{review_id}/dismissals", "pulls/dismiss-review")
async def dismiss_review(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=WRITE)
    pr = _pull(ctx, repo)
    rv = _review(ctx, repo, pr)
    body = await ctx.json()
    if not isinstance(body.get("message"), str):
        raise invalid_request('"message" wasn\'t supplied.')
    try:
        await ctx.service.reviews.dismiss(repo, pr, rv, ctx.identity, message=body["message"],
                                          request_id=ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_review(ctx.render, repo, rv))
