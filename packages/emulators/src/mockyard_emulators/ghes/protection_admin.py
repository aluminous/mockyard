"""Admin surface for branch protection (``/__ghes/repos/{owner}/{repo}/...``) and webhooks
(``POST /__ghes/hooks``), and the 501 note
for repository rulesets (not emulated; classic branch protection is)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.protection import BranchProtection
from mockyard_emulators.ghes.repohooks import WebhookConfig

if TYPE_CHECKING:
    from mockyard_emulators.ghes.service import GhesService

RULESET_NOTE = (" Rulesets are not emulated; classic branch protection is "
                "(PUT /repos/{owner}/{repo}/branches/{branch}/protection).")


def unimplemented_note(operation_id: str | None) -> str:
    """Extra text for the 501 of an operation the emulator lacks on purpose."""
    oid = operation_id or ""
    if "ruleset" in oid or "rule-suite" in oid or oid == "repos/get-branch-rules":
        return RULESET_NOTE
    return ""


def protection_admin_routes(service: GhesService) -> list[Route]:
    def lookup(request: Request) -> tuple[object, str] | JSONResponse:
        pp = request.path_params
        repo = service.store.get(pp["owner"], pp["repo"])
        if repo is None:
            return JSONResponse({"error": "no such repository"}, status_code=404)
        return repo, pp.get("branch", "")

    async def put(request: Request) -> Response:
        found = lookup(request)
        if isinstance(found, JSONResponse):
            return found
        repo, branch = found
        body = await request.json() if await request.body() else {}
        try:
            p = BranchProtection.model_validate(body)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        await service.protection.put(repo, branch, p, Identity("anonymous"), None)  # type: ignore[arg-type]
        return JSONResponse({"branch": branch, "protection": p.model_dump()})

    async def delete(request: Request) -> Response:
        found = lookup(request)
        if isinstance(found, JSONResponse):
            return found
        repo, branch = found
        await service.protection.put(repo, branch, None, Identity("anonymous"), None)  # type: ignore[arg-type]
        return JSONResponse({"branch": branch, "protection": None})

    async def summary(request: Request) -> Response:
        found = lookup(request)
        if isinstance(found, JSONResponse):
            return found
        repo, _ = found
        return JSONResponse({"protection": service.protection.summary(repo)})  # type: ignore[arg-type]

    async def create_hook(request: Request) -> Response:
        """``{"org": ...}`` or ``{"repo": "owner/name"}`` plus the ``WebhookConfig`` keys;
        creates the hook without a permission check and sends its ``ping``."""
        body = await request.json() if await request.body() else {}
        org, full = body.pop("org", None), body.pop("repo", None)
        try:
            cfg = WebhookConfig.model_validate(body)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        hooks = service.repo_hooks
        if full is not None:
            owner, _, name = str(full).partition("/")
            repo = service.store.get(owner, name)
            if repo is None:
                return JSONResponse({"error": "no such repository"}, status_code=404)
            hook = hooks.create("repository", repo.owner, repo.id, cfg, None)
        else:
            acct = service.account(str(org or ""))
            if acct is None or acct.type != "Organization":
                return JSONResponse({"error": "no such organization"}, status_code=404)
            hook = hooks.create("organization", acct.login, acct.id, cfg, None)
        sender = Identity("user", login=service.config.users[0].login)
        service.webhooks.ping_hook(hook, sender)
        return JSONResponse(hooks.state(hook), status_code=201)

    return [
        Route("/hooks", create_hook, methods=["POST"]),
        Route("/repos/{owner}/{repo}/branches/{branch:path}/protection", put,
              methods=["PUT"]),
        Route("/repos/{owner}/{repo}/branches/{branch:path}/protection", delete,
              methods=["DELETE"]),
        Route("/repos/{owner}/{repo}/protection", summary, methods=["GET"]),
    ]
