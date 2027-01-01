"""Git database API: refs, commits, trees, blobs, tags."""

from __future__ import annotations

import base64
import binascii
from typing import Any

from mockyard_emulators.ghes.plumbing import (
    SHA_RE,
    Change,
    Person,
    RefInfo,
    parse_iso,
    parse_person,
)
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id
from mockyard_emulators.ghes.rest.core import (
    ApiError,
    ApiResponse,
    Ctx,
    invalid_request,
    not_found,
    service_error,
)
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.rest.render import b64_lines
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

TREE_LIMIT = 100_000


def _full_ref(ref: str) -> str:
    ref = ref.strip("/")
    return ref if ref.startswith("refs/") else f"refs/{ref}"


def _read_only(ref: str) -> None:
    """Pull-request refs belong to their pull request (assumed answer, as for a failed update)."""
    if ref.startswith("refs/pull/"):
        raise ApiError(422, "Reference update failed")


async def _ref_info(ctx: Ctx, repo: RepoMeta, name: str) -> RefInfo | None:
    for r in await ctx.service.store.git(repo).refs(name):
        if r.name == name:
            return r
    return None


@routes.op(
    "GET",
    "/repos/{owner}/{repo}/git/ref/{ref}",
    "git/get-ref",
    also=("/repos/{owner}/{repo}/git/refs", "/repos/{owner}/{repo}/git/refs/{legacy_ref}"),
)
async def get_ref(ctx: Ctx) -> ApiResponse:
    """``git/ref/{ref}`` is one ref by its exact name. The legacy ``git/refs[/{ref}]`` also
    takes a prefix and then answers with a list; no match is a 404 there, not ``[]``."""
    repo = ctx.repo()
    legacy = "ref" not in ctx.params
    name = _full_ref(ctx.params.get("legacy_ref", "") if legacy else ctx.params["ref"])
    info = await _ref_info(ctx, repo, name)
    if info is not None:
        return ApiResponse(ctx.render.git_ref(repo, info))
    refs = [r for r in await ctx.service.store.git(repo).refs() if r.name.startswith(name)] \
        if legacy else []
    if not refs:
        raise not_found()
    page, link = ctx.paginate(refs)
    return ApiResponse([ctx.render.git_ref(repo, r) for r in page], link=link)


@routes.op(
    "GET",
    "/repos/{owner}/{repo}/git/matching-refs/{ref}",
    "git/list-matching-refs",
    also=("/repos/{owner}/{repo}/git/matching-refs/",),
)
async def matching_refs(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    prefix = _full_ref(ctx.params.get("ref", "")) if ctx.params.get("ref") else "refs/"
    refs = [r for r in await ctx.service.store.git(repo).refs() if r.name.startswith(prefix)]
    page, link = ctx.paginate(refs)
    return ApiResponse([ctx.render.git_ref(repo, r) for r in page], link=link)


async def _object_exists(ctx: Ctx, repo: RepoMeta, sha: Any) -> str | None:
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        return None
    return await ctx.service.store.git(repo).object_type(sha)


@routes.op("POST", "/repos/{owner}/{repo}/git/refs", "git/create-ref")
async def create_ref(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    ref, sha = body.get("ref"), body.get("sha")
    if not isinstance(ref, str):
        raise invalid_request('"ref" wasn\'t supplied.')
    if not isinstance(sha, str):
        raise invalid_request('"sha" wasn\'t supplied.')
    git = ctx.service.store.git(repo)
    if await git.is_empty():
        raise ApiError(409, "Git Repository is empty.")
    if not ref.startswith("refs/") or ref.count("/") < 2 or not await git.check_ref_format(ref):
        raise ApiError(422, "Reference name is invalid")
    _read_only(ref)
    if await _object_exists(ctx, repo, sha) is None:
        raise ApiError(422, "Object does not exist")
    if await git.ref_sha(ref) is not None:
        raise ApiError(422, "Reference already exists")
    try:
        await ctx.service.set_ref(
            repo, ref, sha, expected_old=None, identity=ctx.identity, request_id=ctx.request_id
        )
    except ServiceError as exc:
        if exc.status == 409:
            raise ApiError(422, "Reference already exists") from None
        raise service_error(exc) from None
    info = await _ref_info(ctx, repo, ref)
    assert info is not None
    out = ctx.render.git_ref(repo, info)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("PATCH", "/repos/{owner}/{repo}/git/refs/{ref}", "git/update-ref")
async def update_ref(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    sha = body.get("sha")
    if not isinstance(sha, str):
        raise invalid_request('"sha" wasn\'t supplied.')
    ref = _full_ref(ctx.params["ref"])
    git = ctx.service.store.git(repo)
    if await git.ref_sha(ref) is None:
        raise ApiError(422, "Reference does not exist")
    _read_only(ref)
    if await _object_exists(ctx, repo, sha) is None:
        raise ApiError(422, "Object does not exist")
    try:
        await ctx.service.set_ref(
            repo,
            ref,
            sha,
            expected_old=None,
            identity=ctx.identity,
            request_id=ctx.request_id,
            force=bool(body.get("force", False)),
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    info = await _ref_info(ctx, repo, ref)
    assert info is not None
    return ApiResponse(ctx.render.git_ref(repo, info))


@routes.op("DELETE", "/repos/{owner}/{repo}/git/refs/{ref}", "git/delete-ref")
async def delete_ref(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    ref = _full_ref(ctx.params["ref"])
    _read_only(ref)
    try:
        await ctx.service.set_ref(
            repo, ref, None, expected_old=None, identity=ctx.identity, request_id=ctx.request_id
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(status=204)


# ------------------------------------------------------------------------------ objects


@routes.op("GET", "/repos/{owner}/{repo}/git/commits/{commit_sha}", "git/get-commit")
async def get_git_commit(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = ctx.params["commit_sha"]
    if await _object_exists(ctx, repo, sha) != "commit":
        raise not_found()
    commit = await ctx.service.store.git(repo).read_commit(sha)
    return ApiResponse(ctx.render.git_commit(repo, commit))


@routes.op("GET", "/repos/{owner}/{repo}/git/trees/{tree_sha}", "git/get-tree")
async def get_tree(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    tree = await git.resolve_tree(ctx.params["tree_sha"])
    if tree is None:
        raise not_found()
    recursive = "recursive" in ctx.query
    entries = await git.ls_tree(tree, recursive=recursive)
    truncated = len(entries) > TREE_LIMIT
    return ApiResponse(
        {
            "sha": tree,
            "url": f"{ctx.urls.repo_api(repo)}/git/trees/{tree}",
            "tree": [ctx.render.tree_entry(repo, e) for e in entries[:TREE_LIMIT]],
            "truncated": truncated,
        }
    )


@routes.op("GET", "/repos/{owner}/{repo}/git/blobs/{file_sha}", "git/get-blob")
async def get_blob(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = ctx.params["file_sha"]
    if not SHA_RE.match(sha):
        raise ApiError(
            422, "The sha parameter must be exactly 40 characters and contain only [0-9a-f]."
        )
    if await _object_exists(ctx, repo, sha) != "blob":
        raise not_found()
    data = await ctx.service.store.git(repo).cat_blob(sha)
    if ctx.media.param == "raw":
        return ApiResponse(raw=data, content_type="application/vnd.github.raw")
    return ApiResponse(
        {
            "sha": sha,
            "node_id": legacy_node_id("Blob", f"{repo.id}:{sha}"),
            "size": len(data),
            "url": f"{ctx.urls.repo_api(repo)}/git/blobs/{sha}",
            "content": b64_lines(data),
            "encoding": "base64",
        }
    )


@routes.op("POST", "/repos/{owner}/{repo}/git/blobs", "git/create-blob")
async def create_blob(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    content = body.get("content")
    if not isinstance(content, str):
        raise invalid_request('"content" wasn\'t supplied.')
    encoding = body.get("encoding", "utf-8")
    if encoding == "base64":
        try:
            data = base64.b64decode(content, validate=False)
        except (binascii.Error, ValueError):
            raise invalid_request("content is not valid Base64") from None
    elif encoding in ("utf-8", "utf8"):
        data = content.encode()
    else:
        raise ApiError(
            422,
            "Validation Failed",
            errors=[{"resource": "Blob", "field": "encoding", "code": "invalid"}],
        )
    sha = await ctx.service.store.git(repo).hash_object(data)
    url = f"{ctx.urls.repo_api(repo)}/git/blobs/{sha}"
    return ApiResponse({"url": url, "sha": sha}, status=201, headers={"Location": url})


@routes.op("POST", "/repos/{owner}/{repo}/git/trees", "git/create-tree")
async def create_tree(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    items = body.get("tree")
    if not isinstance(items, list):
        raise invalid_request('"tree" wasn\'t supplied.')
    git = ctx.service.store.git(repo)
    base = body.get("base_tree")
    base_tree = None
    if base is not None:
        base_tree = await git.resolve_tree(base) if isinstance(base, str) else None
        if base_tree is None:
            raise ApiError(422, "Invalid tree info", errors=[{"code": "invalid",
                                                             "field": "base_tree"}])
    changes: list[Change] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise invalid_request(f"For 'items', tree[{i}] must have a \"path\".")
        mode = str(item.get("mode", "100644"))
        if mode not in ("100644", "100755", "040000", "160000", "120000"):
            raise ApiError(422, f"tree.mode contains an invalid value: {mode}")
        path = item["path"].strip("/")
        if "content" in item:
            content = item["content"]
            if not isinstance(content, str):
                raise invalid_request(f"For 'items', tree[{i}].content must be a string.")
            changes.append(Change(path, mode, content=content.encode()))
        elif item.get("sha") is None:
            if base_tree is None or await git.entry_at_tree(base_tree, path) is None:
                raise ApiError(
                    422,
                    "Invalid tree info",
                    errors=[{"code": "invalid", "field": f"tree[{i}].path",
                             "message": f"{path} does not exist"}],
                )
            changes.append(Change(path))
        else:
            sha = item["sha"]
            expected = {"040000": "tree", "160000": None}.get(mode, "blob")
            actual = await _object_exists(ctx, repo, sha)
            if mode == "160000":
                if not isinstance(sha, str) or not SHA_RE.match(sha):
                    raise ApiError(422, "Invalid tree info")
            elif actual != expected:
                raise ApiError(
                    422,
                    "Invalid tree info",
                    errors=[{"code": "invalid", "field": f"tree[{i}].sha"}],
                )
            changes.append(Change(path, mode, sha=sha))
    tree = await git.build_tree(base_tree, changes)
    entries = await git.ls_tree(tree)
    url = f"{ctx.urls.repo_api(repo)}/git/trees/{tree}"
    return ApiResponse(
        {
            "sha": tree,
            "url": url,
            "tree": [ctx.render.tree_entry(repo, e) for e in entries],
            "truncated": False,
        },
        status=201,
        headers={"Location": url},
    )


def _git_person(value: Any, key: str, fallback: Person) -> Person:
    if value is None:
        return fallback
    if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not isinstance(
        value.get("email"), str
    ):
        raise invalid_request(f'"{key}" must have "name" and "email".')
    date = value.get("date") or fallback.date
    try:
        parse_iso(date)
    except ValueError:
        raise invalid_request(f'"{key}.date" is not a valid date-time.') from None
    return Person(value["name"], value["email"], date)


@routes.op("POST", "/repos/{owner}/{repo}/git/commits", "git/create-commit")
async def create_commit(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    message, tree = body.get("message"), body.get("tree")
    if not isinstance(message, str):
        raise invalid_request('"message" wasn\'t supplied.')
    if not isinstance(tree, str):
        raise invalid_request('"tree" wasn\'t supplied.')
    git = ctx.service.store.git(repo)
    if await _object_exists(ctx, repo, tree) != "tree":
        raise ApiError(422, "Tree SHA does not exist")
    parents = body.get("parents") or []
    if not isinstance(parents, list):
        raise invalid_request('"parents" must be an array.')
    for p in parents:
        if await _object_exists(ctx, repo, p) != "commit":
            raise ApiError(422, "Parent SHA does not exist or is not a commit object")
    default = ctx.service.person_for(ctx.identity)
    author = _git_person(body.get("author"), "author", default)
    committer = _git_person(body.get("committer"), "committer", author)
    msg = message if message.endswith("\n") else message + "\n"
    sha = await git.commit_tree(tree, list(parents), msg, author, committer)
    out = ctx.render.git_commit(repo, await git.read_commit(sha))
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("GET", "/repos/{owner}/{repo}/git/tags/{tag_sha}", "git/get-tag")
async def get_tag(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = ctx.params["tag_sha"]
    if await _object_exists(ctx, repo, sha) != "tag":
        raise not_found()
    raw = await ctx.service.store.git(repo).git.run("cat-file", "tag", sha)
    header, _, message = raw.decode("utf-8", "replace").partition("\n\n")
    fields: dict[str, str] = {}
    for line in header.split("\n"):
        k, _, v = line.partition(" ")
        fields.setdefault(k, v)
    tagger = parse_person(fields.get("tagger", ""))
    R = ctx.urls.repo_api(repo)
    obj_type = fields.get("type", "commit")
    kind = {"commit": "commits", "tree": "trees", "blob": "blobs", "tag": "tags"}[obj_type]
    signature_start = message.find("-----BEGIN PGP SIGNATURE-----")
    text = message if signature_start < 0 else message[:signature_start]
    return ApiResponse(
        {
            "node_id": legacy_node_id("Tag", f"{repo.id}:{sha}"),
            "tag": fields.get("tag", ""),
            "sha": sha,
            "url": f"{R}/git/tags/{sha}",
            "message": text,
            "tagger": {"date": tagger.date, "email": tagger.email, "name": tagger.name},
            "object": {
                "sha": fields.get("object", ""),
                "type": obj_type,
                "url": f"{R}/git/{kind}/{fields.get('object', '')}",
            },
            "verification": {
                "verified": False,
                "reason": "unsigned",
                "signature": None,
                "payload": None,
            },
        }
    )
