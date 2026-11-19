"""GHES-shaped answers for injected faults (``mockyard.runtime.service.NativeErrors``).

A fault with ``status`` and no ``body`` answers what the emulator itself answers for an error
on that path: under ``/api/v3`` the REST error body (``message``, ``documentation_url``,
``status``) with the usual ``X-GitHub-*`` and rate-limit headers, built by the same code as
real errors; elsewhere (git, raw) a plain-text line. Presets:

* ``bad_credentials`` / ``expired_token``: 401 ``Bad credentials`` (what an unknown, expired or
  revoked token gets);
* ``rate_limited``: 403 ``API rate limit exceeded for <login>.`` with
  ``X-RateLimit-Remaining: 0`` (the emulator's own rate limit, exhausted).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Scope

from mockyard.ghes.identity import Identity
from mockyard.ghes.rest.core import ApiError, RateState, parse_accept
from mockyard.runtime.service import Answer, phrase, response_answer

if TYPE_CHECKING:
    from mockyard.ghes.app import GhesEmulator

API_PREFIX = "/api/v3"


class GhesErrors:
    presets = {"bad_credentials": 401, "expired_token": 401, "rate_limited": 403}

    def __init__(self, emulator: GhesEmulator) -> None:
        self.emulator = emulator

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Answer:
        emu = self.emulator
        svc = emu.service
        root = scope.get("root_path", "")
        rel = scope["path"][len(root):] if root and scope["path"].startswith(root) else \
            scope["path"]
        if not (rel == API_PREFIX or rel.startswith(API_PREFIX + "/")):
            return response_answer(Response(f"{status}: {phrase(status)}\n", status,
                                            media_type="text/plain"))
        request = Request(scope)
        api_path = rel[len(API_PREFIX):].rstrip("/") or "/"
        identity = svc.auth.from_header(request.headers.get("authorization"))
        rate = emu._rate_state(scope, identity, count=False)
        match = emu.registry.match(scope["method"], api_path)
        docs = match.docs_url if match else emu.registry.docs_root
        if preset in ("bad_credentials", "expired_token"):
            identity = Identity("invalid", error="Bad credentials")
            message = "Bad credentials"
        elif preset == "rate_limited":
            limit = rate.limit if rate is not None else svc.config.rate_limit.limit
            reset = rate.reset if rate is not None else int(time.time()) + 3600
            rate = RateState(limit, limit, reset)
            message = f"API rate limit exceeded for {identity.login or 'this IP address'}."
        else:
            message = "Server Error" if status == 500 else phrase(status)
        resp = emu._error(ApiError(status, message), docs)
        built = emu._finish(request, resp, parse_accept(request.headers.get("accept")),
                            identity, svc.next_request_id(), rate)
        return response_answer(built)
