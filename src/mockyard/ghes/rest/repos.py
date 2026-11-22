"""Repositories, branches, tags, commits and compare."""

from __future__ import annotations

import re
from typing import Any

from mockyard.ghes.config import NAME_RE
from mockyard.ghes.plumbing import RefInfo, parse_iso
from mockyard.ghes.repos import RepoMeta, legacy_node_id
from mockyard.ghes.rest.core import (
    ApiError,
    ApiResponse,
    Ctx,
    invalid_request,
    not_found,
    service_error,
    validation,
)
from mockyard.ghes.rest.registry import RouteTable
from mockyard.ghes.service import Account, ServiceError

routes = RouteTable()

EMPTY_REPO = "Git Repository is empty."
MAX_COMPARE_COMMITS = 250
MAX_COMPARE_FILES = 300
FILES_PER_PAGE = 300
MAX_COMMIT_FILES = 3000


# ----------------------------------------------------------------------- repositories


def _sort_repos(ctx: Ctx, repos: list[RepoMeta]) -> list[RepoMeta]:
    sort = ctx.query.get("sort", "created")
    direction = ctx.query.get("direction") or ("asc" if sort == "full_name" else "desc")
    keys = {
        "created": lambda r: (r.created_at, r.id),
        "updated": lambda r: (r.updated_at, r.id),
        "pushed": lambda r: (r.pushed_at, r.id),
        "full_name": lambda r: (r.full_name.lower(), r.id),
    }
    return sorted(repos, key=keys.get(sort, keys["created"]), reverse=direction == "desc")


@routes.op("GET", "/orgs/{org}/repos", "repos/list-for-org")
async def list_for_org(ctx: Ctx) -> ApiResponse:
    org = ctx.service.account(ctx.params["org"])
    if org is None or org.type != "Organization":
        raise not_found()
    typ = ctx.query.get("type", "all")
    repos = [
        r
        for r in ctx.service.store.all()
        if r.owner.lower() == org.login.lower() and ctx.service.can_read(r, ctx.identity)
    ]
    if typ == "public":
        repos = [r for r in repos if r.visibility == "public"]
    elif typ == "private":
        repos = [r for r in repos if r.visibility == "private"]
    elif typ == "internal":
        repos = [r for r in repos if r.visibility == "internal"]
    elif typ == "forks":
        repos = []
    page, link = ctx.paginate(_sort_repos(ctx, repos))
    return ApiResponse([ctx.render.minimal_repository(r, ctx.identity) for r in page], link=link)


async def _create(ctx: Ctx, owner: Account) -> ApiResponse:
    body = await ctx.json()
    name = body.get("name")
    if not isinstance(name, str) or not name:
        raise invalid_request('"name" wasn\'t supplied.')
    name = re.sub(r"[^A-Za-z0-9._-]", "-", name)
    if not NAME_RE.match(name) or name in (".", ".."):
        raise validation(
            [{"resource": "Repository", "code": "custom", "field": "name",
              "message": "name is invalid"}]
        )
    visibility = body.get("visibility")
    if visibility not in ("public", "private", "internal"):
        visibility = "private" if body.get("private") else "public"
    try:
        repo = await ctx.service.create_repo(
            owner,
            name,
            identity=ctx.identity,
            visibility=visibility,
            description=body.get("description"),
            homepage=body.get("homepage"),
            auto_init=bool(body.get("auto_init")),
            request_id=ctx.request_id,
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    url = ctx.urls.repo_api(repo)
    return ApiResponse(
        ctx.render.full_repository(repo, ctx.identity), status=201, headers={"Location": url}
    )


@routes.op("POST", "/orgs/{org}/repos", "repos/create-in-org")
async def create_in_org(ctx: Ctx) -> ApiResponse:
    ctx.require_auth()
    org = ctx.service.account(ctx.params["org"])
    if org is None or org.type != "Organization":
        raise not_found()
    if org.members is not None and not ctx.identity.site_admin and (
        (ctx.identity.login or "").lower() not in {m.lower() for m in org.members}
    ):
        raise ApiError(
            403,
            "You need admin access to the organization before adding a repository to it.",
        )
    return await _create(ctx, org)


@routes.op("POST", "/user/repos", "repos/create-for-authenticated-user")
async def create_for_user(ctx: Ctx) -> ApiResponse:
    identity = ctx.require_auth()
    acct = ctx.service.account(identity.login or "")
    if acct is None:
        raise ApiError(401, "Requires authentication")
    return await _create(ctx, acct)


@routes.op("GET", "/repos/{owner}/{repo}", "repos/get")
async def get_repo(ctx: Ctx) -> ApiResponse:
    return ApiResponse(ctx.render.full_repository(ctx.repo(), ctx.identity))


@routes.op("PATCH", "/repos/{owner}/{repo}", "repos/update")
async def update_repo(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json(required=False)
    changes: dict[str, Any] = {}
    for key in ("name", "description", "homepage", "default_branch"):
        if key in body:
            changes[key] = body[key]
    for key in ("archived", "has_issues", "has_wiki", "has_projects"):
        if key in body:
            changes[key] = bool(body[key])
    if "visibility" in body and body["visibility"] in ("public", "private", "internal"):
        changes["visibility"] = body["visibility"]
    elif "private" in body:
        changes["visibility"] = "private" if body["private"] else "public"
    if "name" in changes and (
        not isinstance(changes["name"], str) or not NAME_RE.match(changes["name"])
    ):
        raise validation(
            [{"resource": "Repository", "code": "custom", "field": "name",
              "message": "name is invalid"}]
        )
    try:
        repo = await ctx.service.update_repo(repo, changes, ctx.identity, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(ctx.render.full_repository(repo, ctx.identity))


@routes.op("DELETE", "/repos/{owner}/{repo}", "repos/delete")
async def delete_repo(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    await ctx.service.delete_repo(repo, ctx.identity, ctx.request_id)
    return ApiResponse(status=204)


# ------------------------------------------------------------------- branches and tags


@routes.op("GET", "/repos/{owner}/{repo}/branches", "repos/list-branches")
async def list_branches(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    refs = await ctx.service.store.git(repo).refs("refs/heads/")
    protected = ctx.query_bool("protected")
    if protected is not None:
        refs = [r for r in refs if (ctx.service.protection.for_ref(repo, r.name) is not None)
                == protected]
    page, link = ctx.paginate(refs)
    return ApiResponse(
        [ctx.render.short_branch(repo, r.name[len("refs/heads/") :], r.sha) for r in page],
        link=link,
    )


@routes.op("GET", "/repos/{owner}/{repo}/branches/{branch}", "repos/get-branch")
async def get_branch(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    name = ctx.params["branch"]
    sha = await git.ref_sha(f"refs/heads/{name}")
    if sha is None:
        raise not_found("Branch not found")
    commit = await git.read_commit(sha)
    return ApiResponse(ctx.render.branch_with_protection(repo, name, commit))


@routes.op("GET", "/repos/{owner}/{repo}/tags", "repos/list-tags")
async def list_tags(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    refs = await ctx.service.store.git(repo).refs("refs/tags/")
    refs.sort(key=lambda r: r.name, reverse=True)
    page, link = ctx.paginate(refs)
    R = ctx.urls.repo_api(repo)
    out = []
    for r in page:
        name = r.name[len("refs/tags/") :]
        out.append(
            {
                "name": name,
                "zipball_url": f"{R}/zipball/refs/tags/{name}",
                "tarball_url": f"{R}/tarball/refs/tags/{name}",
                "commit": {"sha": r.target, "url": f"{R}/commits/{r.target}"},
                "node_id": legacy_node_id("Ref", f"{repo.id}:{r.name}"),
            }
        )
    return ApiResponse(out, link=link)


# ------------------------------------------------------------------------------ commits


async def _resolve(ctx: Ctx, repo: RepoMeta, ref: str) -> str:
    git = ctx.service.store.git(repo)
    if await git.is_empty():
        raise ApiError(409, EMPTY_REPO)
    sha = await git.resolve_commit(ref)
    if sha is None:
        raise ApiError(422, f"No commit found for SHA: {ref}")
    return sha


@routes.op("GET", "/repos/{owner}/{repo}/commits", "repos/list-commits")
async def list_commits(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    if await git.is_empty():
        raise ApiError(409, EMPTY_REPO)
    start_ref = ctx.query.get("sha") or repo.default_branch
    start = await git.resolve_commit(start_ref)
    if start is None:
        raise not_found()
    args: list[str] = []
    for name in ("since", "until"):
        raw = ctx.query.get(name)
        if raw:
            try:
                moment = parse_iso(raw)
            except ValueError:
                raise ApiError(400, f"Invalid time format for {name}") from None
            args.append(f"--{'since' if name == 'since' else 'until'}={int(moment.timestamp())}")
    author = ctx.query.get("author")
    if author:
        acct = ctx.service.account(author)
        email = ctx.service.email_of(acct) if acct and acct.type == "User" else author
        args.append(f"--author={re.escape(email)}")
    path = ctx.query.get("path")
    per_page, page = ctx.page()
    selection = [*args, start]
    if path:
        selection += ["--", path.strip("/")]
    total = await git.count(*selection)
    page_args = [f"--skip={(page - 1) * per_page}", f"--max-count={per_page}", *args, start]
    if path:
        page_args += ["--", path.strip("/")]
    shas = await git.rev_list(*page_args)
    commits = await git.read_commits(shas)
    link = ctx.link_header(page, per_page, total)
    return ApiResponse([ctx.render.commit(repo, c) for c in commits], link=link)


@routes.op("GET", "/repos/{owner}/{repo}/commits/{ref}", "repos/get-commit")
async def get_commit(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    sha = await _resolve(ctx, repo, ctx.params["ref"])
    if ctx.media.param == "sha":
        return ApiResponse(raw=sha.encode(), content_type="application/vnd.github.sha")
    commit = await git.read_commit(sha)
    base = commit.parents[0] if commit.parents else None
    if ctx.media.param == "diff":
        diff = await git.text_diff(base, sha)
        return ApiResponse(raw=diff.encode(), content_type="application/vnd.github.diff")
    if ctx.media.param == "patch":
        patch = await git.format_patch([sha])
        return ApiResponse(raw=patch.encode(), content_type="application/vnd.github.patch")
    files = await git.diff(base, sha)
    # "If there are more than 300 files in the commit diff ... pagination link headers for the
    # remaining files, up to a limit of 3000 files." (description of repos/get-commit)
    files = files[:MAX_COMMIT_FILES]
    page = max(_int(ctx.query.get("page"), 1), 1)
    start = (page - 1) * FILES_PER_PAGE
    link = ctx.link_header(page, FILES_PER_PAGE, len(files))
    rendered = ctx.render.commit(repo, commit, files=files[start : start + FILES_PER_PAGE])
    if len(files) > FILES_PER_PAGE:
        adds = sum(f.additions for f in files)
        dels = sum(f.deletions for f in files)
        rendered["stats"] = {"total": adds + dels, "additions": adds, "deletions": dels}
    return ApiResponse(rendered, link=link)


def _int(raw: str | None, default: int) -> int:
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


@routes.op("GET", "/repos/{owner}/{repo}/compare/{basehead}", "repos/compare-commits")
async def compare(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    basehead = ctx.params["basehead"]
    if "..." in basehead:
        base_ref, head_ref = basehead.split("...", 1)
    elif ".." in basehead:
        base_ref, head_ref = basehead.split("..", 1)
    else:
        raise not_found()
    if await git.is_empty():
        raise not_found()
    base = await git.resolve_commit(base_ref)
    head = await git.resolve_commit(head_ref)
    if base is None or head is None:
        raise not_found()
    merge_base = await git.merge_base(base, head)
    if merge_base is None:
        raise not_found(f"No common ancestor between {base_ref} and {head_ref}.")
    ahead = await git.count(f"{base}..{head}")
    behind = await git.count(f"{head}..{base}")
    if base == head:
        status = "identical"
    elif behind == 0:
        status = "ahead"
    elif ahead == 0:
        status = "behind"
    else:
        status = "diverged"
    paged = "per_page" in ctx.query or "page" in ctx.query
    link = None
    page_no = 1
    if paged:
        # With paging parameters, commits are paginated (chronological) and files are shown
        # on the first page only (description of repos/compare-commits).
        everything = list(reversed(await git.rev_list(f"{base}..{head}")))
        per_page, page_no = ctx.page()
        shas = everything[(page_no - 1) * per_page : page_no * per_page]
        link = ctx.link_header(page_no, per_page, len(everything))
    else:
        # Without them: at most 250 commits, the last one being the most recent.
        shas = await git.rev_list(f"--max-count={MAX_COMPARE_COMMITS}", f"{base}..{head}")
        shas.reverse()
    if ctx.media.param == "diff":
        text = await git.text_diff(merge_base, head)
        return ApiResponse(raw=text.encode(), content_type="application/vnd.github.diff")
    if ctx.media.param == "patch":
        text = await git.format_patch(shas)
        return ApiResponse(raw=text.encode(), content_type="application/vnd.github.patch")
    commits = await git.read_commits(shas)
    base_commit, mb_commit = await git.read_commits([base, merge_base])
    files = (await git.diff(merge_base, head))[:MAX_COMPARE_FILES] if page_no == 1 else []
    R = ctx.urls.repo_api(repo)
    web = ctx.urls.repo_web(repo)
    return ApiResponse(
        {
            "url": f"{R}/compare/{basehead}",
            "html_url": f"{web}/compare/{basehead}",
            "permalink_url": f"{web}/compare/{repo.owner}:{base}...{repo.owner}:{head}",
            "diff_url": f"{web}/compare/{basehead}.diff",
            "patch_url": f"{web}/compare/{basehead}.patch",
            "base_commit": ctx.render.commit(repo, base_commit),
            "merge_base_commit": ctx.render.commit(repo, mb_commit),
            "status": status,
            "ahead_by": ahead,
            "behind_by": behind,
            "total_commits": ahead,
            "commits": [ctx.render.commit(repo, c) for c in commits],
            "files": [ctx.render.diff_entry(repo, head, f) for f in files],
        },
        link=link,
    )


def ref_short(ref: RefInfo) -> str:
    return ref.name.split("/", 2)[-1]
