"""GHES-shaped answers for injected faults (``mockyard_emulators.core.service.NativeErrors``).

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

from mockyard_emulators.core.service import Answer, phrase, response_answer
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.rest.core import ApiError, RateState, parse_accept

if TYPE_CHECKING:
    from mockyard_emulators.ghes.app import GhesEmulator

API_PREFIX = "/api/v3"


class GhesErrors:
    presets = {"bad_credentials": 401, "expired_token": 401, "rate_limited": 403}

    def __init__(self, emulator: GhesEmulator) -> None:
        self.emulator = emulator

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Answer:
        emu = self.emulator
        svc = emu.service
        label, _, rel = emu.locate(scope)
        prefix = "" if label == "api" else API_PREFIX
        if label not in (None, "api") or not (
                rel == prefix or rel.startswith(prefix + "/")):
            return response_answer(Response(f"{status}: {phrase(status)}\n", status,
                                            media_type="text/plain"))
        request = Request(scope)
        api_path = rel[len(prefix):].rstrip("/") or "/"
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
