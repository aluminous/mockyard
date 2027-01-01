"""Repository labels and the labels of an issue (in the emulator: a pull request)."""

from __future__ import annotations

import json
from typing import Any

from mockyard_emulators.ghes.labels import Label, render_label
from mockyard_emulators.ghes.pulls import PullRequest
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest.core import ApiError, ApiResponse, Ctx, not_found, service_error
from mockyard_emulators.ghes.rest.registry import RouteTable
from mockyard_emulators.ghes.service import ServiceError

routes = RouteTable()

LABEL_WRITE = ("issues", "pull_requests")


def _label(ctx: Ctx, repo: RepoMeta) -> Label:
    label = ctx.service.labels.get(repo, ctx.params["name"])
    if label is None:
        raise not_found()
    return label


def _issue(ctx: Ctx, repo: RepoMeta) -> PullRequest:
    pr = ctx.service.pulls.get(repo, ctx.int_param("issue_number"))
    if pr is None:
        raise not_found()
    return pr


async def _raw_body(ctx: Ctx) -> Any:
    raw = await ctx.request.body()
    if not raw.strip():
        raise ApiError(400, "Problems parsing JSON")
    try:
        return json.loads(raw)
    except ValueError:
        raise ApiError(400, "Problems parsing JSON") from None


def _out(ctx: Ctx, repo: RepoMeta, labels: list[Label]) -> list[dict[str, Any]]:
    return [render_label(ctx.render, repo, lb) for lb in labels]


@routes.op("GET", "/repos/{owner}/{repo}/labels", "issues/list-labels-for-repo")
async def list_labels(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    page, link = ctx.paginate(ctx.service.labels.for_repo(repo))
    return ApiResponse(_out(ctx, repo, page), link=link)


@routes.op("POST", "/repos/{owner}/{repo}/labels", "issues/create-label")
async def create_label(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    body = await ctx.json()
    try:
        label = ctx.service.labels.create(repo, ctx.identity, body.get("name"),
                                          body.get("color"), body.get("description"),
                                          ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    out = render_label(ctx.render, repo, label)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("GET", "/repos/{owner}/{repo}/labels/{name}", "issues/get-label")
async def get_label(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    return ApiResponse(render_label(ctx.render, repo, _label(ctx, repo)))


@routes.op("PATCH", "/repos/{owner}/{repo}/labels/{name}", "issues/update-label")
async def update_label(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    label = _label(ctx, repo)
    body = await ctx.json(required=False)
    try:
        ctx.service.labels.update(repo, label, ctx.identity, body, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(render_label(ctx.render, repo, label))


@routes.op("DELETE", "/repos/{owner}/{repo}/labels/{name}", "issues/delete-label")
async def delete_label(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    ctx.service.labels.delete(repo, _label(ctx, repo), ctx.identity, ctx.request_id)
    return ApiResponse(status=204)


# ------------------------------------------------------------------------- issue labels


@routes.op("GET", "/repos/{owner}/{repo}/issues/{issue_number}/labels",
           "issues/list-labels-on-issue")
async def list_issue_labels(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    pr = _issue(ctx, repo)
    page, link = ctx.paginate(ctx.service.labels.on_issue(repo, pr.number))
    return ApiResponse(_out(ctx, repo, page), link=link)


@routes.op("POST", "/repos/{owner}/{repo}/issues/{issue_number}/labels", "issues/add-labels")
async def add_labels(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    pr = _issue(ctx, repo)
    svc = ctx.service.labels
    try:
        names = svc.parse_names(await _raw_body(ctx), allow_string=False)
        if not names:
            raise ApiError(422, "Validation Failed", errors=[
                {"resource": "Label", "code": "missing_field", "field": "labels"}])
        labels = await svc.add(repo, pr, ctx.identity, names, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(_out(ctx, repo, labels))


@routes.op("PUT", "/repos/{owner}/{repo}/issues/{issue_number}/labels", "issues/set-labels")
async def set_labels(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    pr = _issue(ctx, repo)
    svc = ctx.service.labels
    try:
        names = svc.parse_names(await _raw_body(ctx), allow_string=True)
        labels = await svc.set(repo, pr, ctx.identity, names, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(_out(ctx, repo, labels))


@routes.op("DELETE", "/repos/{owner}/{repo}/issues/{issue_number}/labels",
           "issues/remove-all-labels")
async def remove_all_labels(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    pr = _issue(ctx, repo)
    svc = ctx.service.labels
    await svc.remove(repo, pr, ctx.identity, svc.on_issue(repo, pr.number), ctx.request_id)
    return ApiResponse(status=204)


@routes.op("DELETE", "/repos/{owner}/{repo}/issues/{issue_number}/labels/{name}",
           "issues/remove-label")
async def remove_label(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission=LABEL_WRITE)
    pr = _issue(ctx, repo)
    svc = ctx.service.labels
    key = ctx.params["name"].casefold()
    label = next((lb for lb in svc.on_issue(repo, pr.number) if lb.name.casefold() == key), None)
    if label is None:
        raise not_found("Label does not exist")
    labels = await svc.remove(repo, pr, ctx.identity, [label], ctx.request_id)
    return ApiResponse(_out(ctx, repo, labels))
