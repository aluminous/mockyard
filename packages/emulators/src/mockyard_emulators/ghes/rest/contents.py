"""Repository contents: get (file, directory; json/raw/object), create/update, delete, readme."""

from __future__ import annotations

import base64
import binascii
from typing import Any

from mockyard_emulators.ghes.plumbing import Change, GitRepo, Person, TreeEntry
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
from mockyard_emulators.ghes.rest.render import b64_lines
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

LARGE_FILE = 1024 * 1024
"""Above this size the JSON representation carries no content (``encoding: none``)."""

RAW_TYPE = "application/vnd.github.raw"
MAX_DIRECTORY = 1000
"""The description: "This API has an upper limit of 1,000 files for a directory"."""


def _clean_path(path: str) -> str:
    return path.strip("/")


async def _entry(ctx: Ctx, repo: RepoMeta, ref: str, path: str) -> tuple[str, TreeEntry]:
    git = ctx.service.store.git(repo)
    if await git.is_empty():
        raise not_found("This repository is empty.")
    sha = await git.resolve_commit(ref)
    if sha is None:
        raise not_found(f"No commit found for the ref {ref}")
    entry = await git.entry_at(sha, path)
    if entry is None:
        raise not_found()
    return sha, entry


async def _file_json(ctx: Ctx, repo: RepoMeta, ref: str, e: TreeEntry) -> dict[str, Any]:
    git = ctx.service.store.git(repo)
    out = ctx.render.content_entry(repo, ref, e)
    data = await git.cat_blob(e.sha)
    if e.mode == "120000":
        out["target"] = data.decode("utf-8", "replace")
        return out
    if len(data) > LARGE_FILE:
        out["content"] = ""
        out["encoding"] = "none"
    else:
        out["content"] = b64_lines(data)
        out["encoding"] = "base64"
    return _order_file(out)


def _order_file(out: dict[str, Any]) -> dict[str, Any]:
    keys = ["type", "encoding", "size", "name", "path", "content", "sha", "url", "git_url",
            "html_url", "download_url", "_links"]
    return {k: out[k] for k in keys if k in out} | {k: v for k, v in out.items() if k not in keys}


async def _submodule_json(ctx: Ctx, repo: RepoMeta, ref: str, e: TreeEntry) -> dict[str, Any]:
    out = ctx.render.content_entry(repo, ref, e)
    out["submodule_git_url"] = await _submodule_url(ctx.service.store.git(repo), ref, e.path)
    return out


async def _submodule_url(git: GitRepo, ref: str, path: str) -> str:
    sha = await git.resolve_commit(ref)
    gm = await git.entry_at(sha, ".gitmodules") if sha else None
    if gm is not None:
        text = (await git.cat_blob(gm.sha)).decode("utf-8", "replace")
        current = None
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("path"):
                current = s.split("=", 1)[1].strip()
            elif s.startswith("url") and current == path:
                return s.split("=", 1)[1].strip()
    return "git://invalid/submodule.git"


@routes.op(
    "GET",
    "/repos/{owner}/{repo}/contents/{path}",
    "repos/get-content",
    also=("/repos/{owner}/{repo}/contents",),
)
async def get_content(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    path = _clean_path(ctx.params.get("path", ""))
    ref = ctx.query.get("ref") or repo.default_branch
    commit, entry = await _entry(ctx, repo, ref, path)
    param = ctx.media.param
    if entry.type == "tree":
        children = (await git.ls_tree(entry.sha))[:MAX_DIRECTORY]
        items = [
            ctx.render.content_entry(
                repo,
                ref,
                TreeEntry(c.mode, c.type, c.sha, c.size, f"{path}/{c.path}" if path else c.path),
                listing=True,
            )
            for c in children
        ]
        if param == "object":
            me = ctx.render.content_entry(repo, ref, entry)
            me["name"] = path.rsplit("/", 1)[-1] if path else ""
            me["entries"] = items
            return ApiResponse(me)
        return ApiResponse(items)
    if entry.type == "commit":
        return ApiResponse(await _submodule_json(ctx, repo, ref, entry))
    if entry.mode == "120000":
        target = await _symlink_target(git, commit, entry)
        if target is not None:
            entry = target  # a symlink to a regular file answers with that file
    if param == "raw":
        data = await git.cat_blob(entry.sha)
        return ApiResponse(raw=data, content_type=RAW_TYPE)
    if (entry.size or 0) > LARGE_FILE and param != "object":
        raise ApiError(
            403,
            "This API returns blobs up to 1 MB in size. The requested blob is too large to "
            "fetch via the API, but you can use the raw media type to fetch it.",
            errors=[{"resource": "Blob", "field": "data", "code": "too_large"}],
        )
    return ApiResponse(await _file_json(ctx, repo, ref, entry))


async def _symlink_target(git: GitRepo, commit: str, link: TreeEntry) -> TreeEntry | None:
    target = (await git.cat_blob(link.sha)).decode("utf-8", "replace")
    if target.startswith("/"):
        return None
    parts = link.path.split("/")[:-1]
    for seg in target.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    found = await git.entry_at(commit, "/".join(parts))
    return found if found is not None and found.type == "blob" and found.mode != "120000" else None


@routes.op("GET", "/repos/{owner}/{repo}/readme", "repos/get-readme")
async def get_readme(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    git = ctx.service.store.git(repo)
    ref = ctx.query.get("ref") or repo.default_branch
    if await git.is_empty():
        raise not_found("Not Found")
    sha = await git.resolve_commit(ref)
    if sha is None:
        raise not_found(f"No commit found for the ref {ref}")
    entries = [e for e in await git.ls_tree(sha) if e.type == "blob"]
    readme = next((e for e in entries if e.path.lower().startswith("readme")), None)
    if readme is None:
        raise not_found("Not Found")
    if ctx.media.param == "raw":
        return ApiResponse(raw=await git.cat_blob(readme.sha), content_type=RAW_TYPE)
    return ApiResponse(await _file_json(ctx, repo, ref, readme))


def _person(body: dict[str, Any], key: str, fallback: Person) -> Person:
    value = body.get(key)
    if value is None:
        return fallback
    if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not isinstance(
        value.get("email"), str
    ):
        raise invalid_request(f'"{key}" must have "name" and "email".')
    return Person(value["name"], value["email"], value.get("date") or fallback.date)


def _validate_path(path: str) -> None:
    parts = path.split("/")
    if not path or any(p in ("", ".", "..", ".git") for p in parts):
        raise ApiError(
            422,
            "path contains a malformed path component",
            errors=[{"resource": "Commit", "field": "path", "code": "invalid"}],
        )


async def _file_commit(
    ctx: Ctx, repo: RepoMeta, sha: str, branch: str, path: str | None
) -> dict[str, Any]:
    git = ctx.service.store.git(repo)
    commit = await git.read_commit(sha)
    content = None
    if path is not None:
        entry = await git.entry_at(sha, path)
        if entry is not None:
            content = ctx.render.content_entry(repo, branch, entry)
            content.pop("download_url")
            content["download_url"] = ctx.urls.raw(repo, branch, path)
    rendered = ctx.render.git_commit(repo, commit)
    rendered["message"] = commit.message.rstrip("\n")
    return {"content": content, "commit": rendered}


@routes.op("PUT", "/repos/{owner}/{repo}/contents/{path}", "repos/create-or-update-file-contents")
async def put_content(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    path = _clean_path(ctx.params["path"])
    _validate_path(path)
    message = body.get("message")
    if not isinstance(message, str):
        raise invalid_request('"message" wasn\'t supplied.')
    content_b64 = body.get("content")
    if not isinstance(content_b64, str):
        raise invalid_request('"content" wasn\'t supplied.')
    try:
        data = base64.b64decode(content_b64, validate=False)
    except (binascii.Error, ValueError):
        raise invalid_request("content is not valid Base64") from None
    branch = body.get("branch") or repo.default_branch
    default = ctx.service.person_for(ctx.identity)
    committer = _person(body, "committer", default)
    author = _person(body, "author", committer)
    given_sha = body.get("sha")
    existed = {"value": False}

    async def check(git: GitRepo, parent: str | None) -> None:
        current = await git.entry_at(parent, path) if parent else None
        if current is not None and current.type == "tree":
            raise ServiceError(422, f"{path} is a directory")
        if current is not None:
            existed["value"] = True
            if given_sha is None:
                raise ServiceError(422, "Invalid request.\n\n\"sha\" wasn't supplied.")
            if given_sha != current.sha:
                raise ServiceError(409, f"{path} does not match {given_sha}")

    try:
        sha = await ctx.service.commit_changes(
            repo,
            branch,
            [Change(path, "100644", content=data)],
            message,
            author=author,
            committer=committer,
            identity=ctx.identity,
            request_id=ctx.request_id,
            check=check,
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    out = await _file_commit(ctx, repo, sha, branch, path)
    return ApiResponse(out, status=200 if existed["value"] else 201)


@routes.op("DELETE", "/repos/{owner}/{repo}/contents/{path}", "repos/delete-file")
async def delete_content(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True)
    body = await ctx.json()
    path = _clean_path(ctx.params["path"])
    _validate_path(path)
    message = body.get("message")
    if not isinstance(message, str):
        raise invalid_request('"message" wasn\'t supplied.')
    given_sha = body.get("sha")
    if not isinstance(given_sha, str):
        raise invalid_request('"sha" wasn\'t supplied.')
    branch = body.get("branch") or repo.default_branch
    default = ctx.service.person_for(ctx.identity)
    committer = _person(body, "committer", default)
    author = _person(body, "author", committer)

    async def check(git: GitRepo, parent: str | None) -> None:
        current = await git.entry_at(parent, path) if parent else None
        if current is None or current.type != "blob":
            raise ServiceError(404, "Not Found")
        if current.sha != given_sha:
            raise ServiceError(409, f"{path} does not match {given_sha}")

    try:
        sha = await ctx.service.commit_changes(
            repo,
            branch,
            [Change(path)],
            message,
            author=author,
            committer=committer,
            identity=ctx.identity,
            request_id=ctx.request_id,
            check=check,
        )
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(await _file_commit(ctx, repo, sha, branch, None))
