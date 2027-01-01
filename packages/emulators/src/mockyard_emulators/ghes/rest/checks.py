"""Checks API (runs, suites, preferences) and commit statuses."""

from __future__ import annotations

from typing import Any

from mockyard_emulators.ghes.checks import CheckRun, CheckSuite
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


def _run(ctx: Ctx, repo: RepoMeta) -> CheckRun:
    run = ctx.service.checks.run(repo, ctx.int_param("check_run_id"))
    if run is None:
        raise not_found()
    return run


def _suite(ctx: Ctx, repo: RepoMeta) -> CheckSuite:
    suite = ctx.service.checks.suite(repo, ctx.int_param("check_suite_id"))
    if suite is None:
        raise not_found()
    return suite


def _checks_repo(ctx: Ctx) -> RepoMeta:
    """Writes need an App installation (the service checks ``checks: write``); readable
    repository first so that missing or hidden repositories answer 404."""
    repo = ctx.repo()
    if ctx.identity.kind == "anonymous":
        raise ApiError(401, "Requires authentication")
    return repo


async def _sha(ctx: Ctx, repo: RepoMeta, ref: str) -> str:
    git = ctx.service.store.git(repo)
    if ref.startswith("heads/") or ref.startswith("tags/"):
        ref = "refs/" + ref
    sha = await git.resolve_commit(ref)
    if sha is None:
        raise ApiError(422, f"No commit found for SHA: {ref}")
    return sha


def _filter_runs(ctx: Ctx, runs: list[CheckRun]) -> list[CheckRun]:
    q = ctx.query
    if q.get("filter", "latest") == "latest":
        runs = ctx.service.checks.latest(runs)
    elif q.get("filter") != "all":
        raise ApiError(422, "Validation Failed",
                       errors=[{"resource": "CheckRun", "field": "filter", "code": "invalid"}])
    if q.get("check_name"):
        runs = [r for r in runs if r.name == q["check_name"]]
    if q.get("status"):
        runs = [r for r in runs if r.status == q["status"]]
    if q.get("app_id"):
        runs = [r for r in runs if str(r.app_id) == q["app_id"]]
    return sorted(runs, key=lambda r: -r.id)


def _runs_page(ctx: Ctx, repo: RepoMeta, runs: list[CheckRun]) -> ApiResponse:
    page, link = ctx.paginate(runs)
    return ApiResponse(
        {"total_count": len(runs), "check_runs": [ctx.render.check_run(repo, r) for r in page]},
        link=link,
    )


async def _suite_json(ctx: Ctx, repo: RepoMeta, suite: CheckSuite) -> dict[str, Any]:
    head = await ctx.service.store.git(repo).read_commit(suite.head_sha)
    runs = ctx.service.checks.latest(ctx.service.checks.runs_for(repo, suite_id=suite.id))
    return ctx.render.check_suite(repo, suite, head, len(runs), ctx.identity)


# ----------------------------------------------------------------------------- runs


@routes.op("POST", "/repos/{owner}/{repo}/check-runs", "checks/create")
async def create_run(ctx: Ctx) -> ApiResponse:
    repo = _checks_repo(ctx)
    body = await ctx.json()
    try:
        run = await ctx.service.checks.create_run(repo, ctx.identity, body, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(ctx.render.check_run(repo, run), status=201)


@routes.op("GET", "/repos/{owner}/{repo}/check-runs/{check_run_id}", "checks/get")
async def get_run(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    return ApiResponse(ctx.render.check_run(repo, _run(ctx, repo)))


@routes.op("PATCH", "/repos/{owner}/{repo}/check-runs/{check_run_id}", "checks/update")
async def update_run(ctx: Ctx) -> ApiResponse:
    repo = _checks_repo(ctx)
    run = _run(ctx, repo)
    body = await ctx.json()
    try:
        await ctx.service.checks.update_run(repo, run, ctx.identity, body, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(ctx.render.check_run(repo, run))


@routes.op("GET", "/repos/{owner}/{repo}/check-runs/{check_run_id}/annotations",
           "checks/list-annotations")
async def annotations(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    run = _run(ctx, repo)
    page, link = ctx.paginate(run.annotations)
    return ApiResponse([ctx.render.annotation(repo, run, a) for a in page], link=link)


@routes.op("POST", "/repos/{owner}/{repo}/check-runs/{check_run_id}/rerequest",
           "checks/rerequest-run")
async def rerequest_run(ctx: Ctx) -> ApiResponse:
    repo = _checks_repo(ctx)
    run = _run(ctx, repo)
    try:
        await ctx.service.checks.rerequest_run(repo, run, ctx.identity, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse({}, status=201)


@routes.op("GET", "/repos/{owner}/{repo}/commits/{ref}/check-runs", "checks/list-for-ref")
async def runs_for_ref(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = await _sha(ctx, repo, ctx.params["ref"])
    return _runs_page(ctx, repo, _filter_runs(ctx, ctx.service.checks.runs_for(repo, sha=sha)))


# --------------------------------------------------------------------------- suites


@routes.op("POST", "/repos/{owner}/{repo}/check-suites", "checks/create-suite")
async def create_suite(ctx: Ctx) -> ApiResponse:
    repo = _checks_repo(ctx)
    body = await ctx.json()
    if not isinstance(body.get("head_sha"), str):
        raise invalid_request('"head_sha" wasn\'t supplied.')
    try:
        suite, created = await ctx.service.checks.create_suite(
            repo, ctx.identity, body["head_sha"], ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse(await _suite_json(ctx, repo, suite), status=201 if created else 200)


@routes.op("PATCH", "/repos/{owner}/{repo}/check-suites/preferences",
           "checks/set-suites-preferences")
async def set_preferences(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    identity = ctx.identity
    admin = (identity.kind == "user" and ctx.service.can_write(repo, identity)) or (
        identity.kind == "installation"
        and ctx.service.can_write(repo, identity, "administration"))
    if not identity.authenticated:
        raise ApiError(401, "Requires authentication")
    if not admin:
        raise ApiError(403, "Must have admin rights to Repository.")
    body = await ctx.json()
    items = body.get("auto_trigger_checks")
    if not isinstance(items, list) or not all(
        isinstance(i, dict) and isinstance(i.get("app_id"), int) for i in items
    ):
        raise invalid_request('"auto_trigger_checks" must be an array of {app_id, setting}.')
    for i in items:
        if i["app_id"] not in ctx.service.apps.apps:
            raise ApiError(422, "Validation Failed", errors=[
                {"resource": "CheckSuitePreference", "field": "app_id", "code": "invalid"}])
    ctx.service.checks.set_preferences(repo, items)
    return ApiResponse({
        "preferences": {"auto_trigger_checks": ctx.service.checks.preferences(repo)},
        "repository": ctx.render.minimal_repository(repo, identity),
    })


@routes.op("GET", "/repos/{owner}/{repo}/check-suites/{check_suite_id}", "checks/get-suite")
async def get_suite(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    return ApiResponse(await _suite_json(ctx, repo, _suite(ctx, repo)))


@routes.op("GET", "/repos/{owner}/{repo}/check-suites/{check_suite_id}/check-runs",
           "checks/list-for-suite")
async def runs_for_suite(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    suite = _suite(ctx, repo)
    runs = ctx.service.checks.runs_for(repo, suite_id=suite.id)
    return _runs_page(ctx, repo, _filter_runs(ctx, runs))


@routes.op("POST", "/repos/{owner}/{repo}/check-suites/{check_suite_id}/rerequest",
           "checks/rerequest-suite")
async def rerequest_suite(ctx: Ctx) -> ApiResponse:
    repo = _checks_repo(ctx)
    suite = _suite(ctx, repo)
    try:
        await ctx.service.checks.rerequest_suite(repo, suite, ctx.identity, ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    return ApiResponse({}, status=201)


@routes.op("GET", "/repos/{owner}/{repo}/commits/{ref}/check-suites",
           "checks/list-suites-for-ref")
async def suites_for_ref(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = await _sha(ctx, repo, ctx.params["ref"])
    suites = ctx.service.checks.suites_for(repo, sha)
    if ctx.query.get("app_id"):
        suites = [s for s in suites if str(s.app_id) == ctx.query["app_id"]]
    if ctx.query.get("check_name"):
        names = ctx.query["check_name"]
        suites = [s for s in suites if any(
            r.name == names for r in ctx.service.checks.runs_for(repo, suite_id=s.id))]
    page, link = ctx.paginate(suites)
    return ApiResponse(
        {"total_count": len(suites),
         "check_suites": [await _suite_json(ctx, repo, s) for s in page]},
        link=link,
    )


# ------------------------------------------------------------------------- statuses


@routes.op("POST", "/repos/{owner}/{repo}/statuses/{sha}", "repos/create-commit-status")
async def create_status(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo(write=True, permission="statuses")
    body = await ctx.json()
    try:
        st = await ctx.service.checks.create_status(repo, ctx.identity, ctx.params["sha"], body,
                                                    ctx.request_id)
    except ServiceError as exc:
        raise service_error(exc) from None
    out = ctx.render.commit_status(repo, st)
    return ApiResponse(out, status=201, headers={"Location": out["url"]})


@routes.op("GET", "/repos/{owner}/{repo}/commits/{ref}/statuses",
           "repos/list-commit-statuses-for-ref")
async def list_statuses(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    sha = await _sha(ctx, repo, ctx.params["ref"])
    page, link = ctx.paginate(ctx.service.checks.statuses_for(repo, sha))
    return ApiResponse([ctx.render.commit_status(repo, s) for s in page], link=link)


@routes.op("GET", "/repos/{owner}/{repo}/commits/{ref}/status",
           "repos/get-combined-status-for-ref")
async def combined_status(ctx: Ctx) -> ApiResponse:
    repo = ctx.repo()
    try:
        sha = await _sha(ctx, repo, ctx.params["ref"])
    except ApiError:
        raise not_found() from None
    latest = ctx.service.checks.latest_statuses(repo, sha)
    page, link = ctx.paginate(latest)
    R = ctx.urls.repo_api(repo)
    return ApiResponse(
        {
            "state": ctx.service.checks.combined_state(repo, sha),
            "statuses": [ctx.render.commit_status(repo, s, simple=True) for s in page],
            "sha": sha,
            "total_count": len(latest),
            "repository": ctx.render.minimal_repository(repo, ctx.identity),
            "commit_url": f"{R}/commits/{sha}",
            "url": f"{R}/commits/{sha}/status",
        },
        link=link,
    )
