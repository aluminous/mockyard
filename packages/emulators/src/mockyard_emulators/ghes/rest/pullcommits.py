"""``commits/{commit_sha}/pulls`` and ``pulls/{n}/update-branch``."""

from __future__ import annotations

from mockyard_emulators.ghes.pullcommits import associated_pulls
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found, service_error
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

EMPTY_REPO = "Git Repository is empty."


@routes.op("GET", "/repos/{owner}/{repo}/commits/{commit_sha}/pulls",
           "repos/list-pull-requests-associated-with-commit")
async def commit_pulls(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    if await git.is_empty():
        raise ApiError(409, EMPTY_REPO)
    ref = ctx.params["commit_sha"]
    sha = await git.resolve_commit(ref)
    if sha is None:
        raise ApiError(422, f"No commit found for SHA: {ref}")
    pulls = await associated_pulls(ctx.service, repo, sha)
    page, link = ctx.paginate(pulls)
    out = []
    for pr in page:
        await ctx.service.pulls.refresh(repo, pr)
        out.append(ctx.render.pull_request(repo, pr, ctx.identity, full=False))
    return ApiResponse(out, link=link)


@routes.op("PUT", "/repos/{owner}/{repo}/pulls/{pull_number}/update-branch",
           "pulls/update-branch")
async def update_branch(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    pr = ctx.service.pulls.get(repo, ctx.int_param("pull_number"))
    if pr is None:
        raise not_found()
    body = await ctx.json(required=False)
    expected = body.get("expected_head_sha")
    if expected is not None and not isinstance(expected, str):
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "PullRequest", "field": "expected_head_sha", "code": "invalid"}])
    try:
        await ctx.service.branch_updates.update(repo, pr, ctx.identity, expected,
                                                ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    url = f"{ctx.urls.repo_web(repo)}/pull/{pr.number}"
    return ApiResponse({"message": "Updating pull request branch.", "url": url}, status=202)
