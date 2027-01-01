"""Pull requests, the issue view of a pull request, and issue comments."""

from __future__ import annotations

from typing import Any

from mockyard_emulators.ghes.pulls import IssueComment, PullRequest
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
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

PR_WRITE = ("pull_requests",)
COMMENT_WRITE = ("issues", "pull_requests")


def _pull(ctx: Ctx, repo: RepoMeta, name: str = "pull_number") -> PullRequest:
    pr = ctx.service.pulls.get(repo, ctx.int_param(name))
    if pr is None:
        raise not_found()
    return pr


async def _render(ctx: Ctx, repo: RepoMeta, pr: PullRequest, full: bool = True) -> dict:
    await ctx.service.pulls.refresh(repo, pr)
    return ctx.render.pull_request(repo, pr, ctx.identity, full=full)


@routes.op("GET", "/repos/{owner}/{repo}/pulls", "pulls/list")
async def list_pulls(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    state = ctx.query.get("state", "open")
    if state not in ("open", "closed", "all"):
        raise ApiError(422, "Validation Failed",
                       errors=[{"resource": "Search", "field": "state", "code": "invalid"}])
    pulls = [p for p in ctx.service.pulls.for_repo(repo) if state == "all" or p.state == state]
    head = ctx.query.get("head")
    if head:
        owner, _, ref = head.partition(":") if ":" in head else (repo.owner, "", head)
        pulls = [p for p in pulls if owner.lower() == repo.owner.lower() and p.head_ref == ref]
    base = ctx.query.get("base")
    if base:
        pulls = [p for p in pulls if p.base_ref == base]
    sort = ctx.query.get("sort", "created")
    direction = ctx.query.get("direction") or ("desc" if sort == "created" else "asc")
    keys = {
        "created": lambda p: (p.created_at, p.number),
        "updated": lambda p: (p.updated_at, p.number),
        "popularity": lambda p: (p.comments, p.number),
        "long-running": lambda p: (p.created_at, p.number),
    }
    pulls.sort(key=keys.get(sort, keys["created"]), reverse=direction == "desc")
    page, link = ctx.paginate(pulls)
    return ApiResponse([await _render(ctx, repo, p, full=False) for p in page], link=link)


@routes.op("POST", "/repos/{owner}/{repo}/pulls", "pulls/create")
async def create_pull(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=PR_WRITE)
    body = await ctx.json()
    for key in ("head", "base"):
        if not isinstance(body.get(key), str) or not body[key]:
            raise invalid_request(f'"{key}" wasn\'t supplied.')
    if "issue" in body:
        raise ApiError(422, "Validation Failed", errors=[
            {"resource": "PullRequest", "field": "issue", "code": "invalid",
             "message": "The emulator has no issues to convert."}])
    title = body.get("title")
    if not isinstance(title, str) or not title:
        raise ApiError(422, "Validation Failed",
                       errors=[{"resource": "PullRequest", "field": "title",
                                "code": "missing_field"}])
    try:
        pr = await ctx.service.pulls.create(
            repo, ctx.identity, title=title, body=body.get("body"), head=body["head"],
            base=body["base"], draft=bool(body.get("draft")),
            maintainer_can_modify=bool(body.get("maintainer_can_modify")),
            request_id=ctx.request_id,
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    out = await _render(ctx, repo, pr)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("GET", "/repos/{owner}/{repo}/pulls/{pull_number}", "pulls/get")
async def get_pull(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    if ctx.media.param in ("diff", "patch"):
        git = ctx.service.store.git(repo)
        if ctx.media.param == "diff":
            base = await git.merge_base(pr.base_sha, pr.head_sha)
            text = await git.text_diff(base, pr.head_sha)
        else:
            text = await git.format_patch(await ctx.service.pulls.commits(repo, pr))
        ctype = f"application/vnd.github.{ctx.media.param}"
        return ApiResponse(raw=text.encode(), content_type=ctype)
    return ApiResponse(await _render(ctx, repo, pr))


@routes.op("PATCH", "/repos/{owner}/{repo}/pulls/{pull_number}", "pulls/update")
async def update_pull(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=PR_WRITE)
    pr = _pull(ctx, repo)
    body = await ctx.json(required=False)
    try:
        await ctx.service.pulls.update(repo, pr, ctx.identity, body, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(await _render(ctx, repo, pr))


@routes.op("GET", "/repos/{owner}/{repo}/pulls/{pull_number}/commits", "pulls/list-commits")
async def pull_commits(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    await ctx.service.pulls.refresh(repo, pr)
    shas = await ctx.service.pulls.commits(repo, pr)
    page, link = ctx.paginate(shas)
    commits = await ctx.service.store.git(repo).read_commits(page)
    return ApiResponse([ctx.render.commit(repo, c) for c in commits], link=link)


@routes.op("GET", "/repos/{owner}/{repo}/pulls/{pull_number}/files", "pulls/list-files")
async def pull_files(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    await ctx.service.pulls.refresh(repo, pr)
    files = await ctx.service.pulls.files(repo, pr)
    page, link = ctx.paginate(files)
    return ApiResponse([ctx.render.diff_entry(repo, pr.head_sha, f) for f in page], link=link)


@routes.op("GET", "/repos/{owner}/{repo}/pulls/{pull_number}/merge", "pulls/check-if-merged")
async def check_merged(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo)
    if not pr.merged:
        raise not_found()
    return ApiResponse(status=204)


@routes.op("PUT", "/repos/{owner}/{repo}/pulls/{pull_number}/merge", "pulls/merge")
async def merge_pull(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="contents")
    pr = _pull(ctx, repo)
    body = await ctx.json(required=False)
    method = body.get("merge_method", "merge")
    try:
        sha = await ctx.service.pulls.merge(
            repo, pr, ctx.identity, method=method, sha=body.get("sha"),
            commit_title=body.get("commit_title"), commit_message=body.get("commit_message"),
            request_id=ctx.request_id,
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse({"sha": sha, "merged": True, "message": "Pull Request successfully merged"})


# --------------------------------------------------------------------- issues view


@routes.op("GET", "/repos/{owner}/{repo}/issues/{issue_number}", "issues/get")
async def get_issue(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo, "issue_number")
    return ApiResponse(ctx.render.issue_for_pull(repo, pr))


def _comment(ctx: Ctx, repo: RepoMeta) -> IssueComment:
    c = ctx.service.pulls.comment(repo, ctx.int_param("comment_id"))
    if c is None:
        raise not_found()
    return c


def _body(raw: dict[str, Any]) -> str:
    body = raw.get("body")
    if not isinstance(body, str):
        raise invalid_request('"body" wasn\'t supplied.')
    return body


@routes.op("GET", "/repos/{owner}/{repo}/issues/{issue_number}/comments", "issues/list-comments")
async def list_comments(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _pull(ctx, repo, "issue_number")
    comments = ctx.service.pulls.comments_for(repo, pr.number)
    since = ctx.query.get("since")
    if since:
        comments = [c for c in comments if c.updated_at >= since]
    page, link = ctx.paginate(comments)
    return ApiResponse([ctx.render.issue_comment(repo, c) for c in page], link=link)


@routes.op("POST", "/repos/{owner}/{repo}/issues/{issue_number}/comments",
           "issues/create-comment")
async def create_comment(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=COMMENT_WRITE)
    pr = _pull(ctx, repo, "issue_number")
    body = _body(await ctx.json())
    c = await ctx.service.pulls.add_comment(repo, pr, ctx.identity, body, ctx.request_id)
    out = ctx.render.issue_comment(repo, c)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("GET", "/repos/{owner}/{repo}/issues/comments", "issues/list-comments-for-repo")
async def list_repo_comments(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    comments = ctx.service.pulls.comments_for(repo)
    if ctx.query.get("direction") == "desc":
        comments.reverse()
    page, link = ctx.paginate(comments)
    return ApiResponse([ctx.render.issue_comment(repo, c) for c in page], link=link)


@routes.op("GET", "/repos/{owner}/{repo}/issues/comments/{comment_id}", "issues/get-comment")
async def get_comment(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    return ApiResponse(ctx.render.issue_comment(repo, _comment(ctx, repo)))


@routes.op("PATCH", "/repos/{owner}/{repo}/issues/comments/{comment_id}",
           "issues/update-comment")
async def update_comment(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=COMMENT_WRITE)
    c = _comment(ctx, repo)
    body = _body(await ctx.json())
    await ctx.service.pulls.edit_comment(repo, c, ctx.identity, body, ctx.request_id)
    return ApiResponse(ctx.render.issue_comment(repo, c))


@routes.op("DELETE", "/repos/{owner}/{repo}/issues/comments/{comment_id}",
           "issues/delete-comment")
async def delete_comment(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=COMMENT_WRITE)
    c = _comment(ctx, repo)
    await ctx.service.pulls.delete_comment(repo, c, ctx.identity, ctx.request_id)
    return ApiResponse(status=204)
