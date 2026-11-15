"""GHES as a GitHub App: JWT -> installation token, REST reads and PR comments, plus webhook
signature checks.

Calls (docs/ghes.md, GHES 3.16 REST description):
  GET  /repos/{owner}/{repo}/installation              (JWT; when the payload has none)
  POST /app/installations/{id}/access_tokens           (JWT) -> ghs_ token, cached to expiry
  GET  /repos/{owner}/{repo}/pulls/{n}                  (token)
  GET  /repos/{owner}/{repo}/commits/{sha}              (token)
  GET  /repos/{owner}/{repo}/branches/{branch}          (token)
  POST /repos/{owner}/{repo}/issues/{n}/comments        (token)
  POST /repos/{owner}/{repo}/check-runs                 (token; needs checks: write)
  PATCH /repos/{owner}/{repo}/check-runs/{id}           (token)
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from mockyard.standin.config import GithubConfig, HttpConfig
from mockyard.standin.jwt import AppJwt
from mockyard.standin.outbound import RETRYABLE, OutboundError, Sleep, body_of, call

ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _parse_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class GithubApp:
    def __init__(self, cfg: GithubConfig, http: HttpConfig, client: httpx.AsyncClient, *,
                 key_path: str | None, now: Callable[[], float], sleep: Sleep) -> None:
        self.cfg = cfg
        self.http = http
        self.client = client
        self.jwt = AppJwt(cfg.app_id, key_path)
        self.now = now
        self.sleep = sleep
        self.base = cfg.api_url.rstrip("/")
        self._tokens: dict[int, tuple[str, float]] = {}

    def clear(self) -> None:
        self._tokens.clear()

    def _headers(self, auth: str) -> dict[str, str]:
        return {"Accept": ACCEPT, "Authorization": auth, "User-Agent": self.cfg.user_agent,
                "X-GitHub-Api-Version": API_VERSION}

    async def _raw(self, method: str, path: str, auth: str, **kw: Any) -> httpx.Response:
        return await call(self.client, "ghes", method, self.base + path, self.http,
                          headers=self._headers(auth), sleep=self.sleep,
                          retry_transport=method == "GET",
                          retry_statuses=RETRYABLE if method == "GET" else (), **kw)

    async def installation_id(self, owner: str, repo: str) -> int:
        resp = await self._raw("GET", f"/repos/{owner}/{repo}/installation",
                               f"Bearer {self.jwt.token(self.now())}")
        if resp.status_code != 200:
            raise OutboundError("ghes", "GET", f"/repos/{owner}/{repo}/installation",
                                f"answered {resp.status_code}", resp.status_code, body_of(resp))
        return int(resp.json()["id"])

    async def token(self, installation: int) -> str:
        cached = self._tokens.get(installation)
        if cached and cached[1] - 60 > self.now():
            return cached[0]
        path = f"/app/installations/{installation}/access_tokens"
        resp = await self._raw("POST", path, f"Bearer {self.jwt.token(self.now())}", json={})
        if resp.status_code != 201:
            raise OutboundError("ghes", "POST", path, f"answered {resp.status_code}",
                                resp.status_code, body_of(resp))
        data = resp.json()
        expires = _parse_time(data.get("expires_at")) or self.now() + 3000
        self._tokens[installation] = (data["token"], expires)
        return data["token"]

    async def rest(self, installation: int, method: str, path: str,
                   ok: tuple[int, ...] = (200,), **kw: Any) -> Any:
        """Call as the installation; a 401 drops the cached token and retries once."""
        for attempt in (1, 2):
            token = await self.token(installation)
            resp = await self._raw(method, path, f"token {token}", **kw)
            if resp.status_code == 401 and attempt == 1:
                self._tokens.pop(installation, None)
                continue
            if resp.status_code not in ok:
                raise OutboundError("ghes", method, path, f"answered {resp.status_code}",
                                    resp.status_code, body_of(resp))
            return body_of(resp)
        raise AssertionError("unreachable")  # pragma: no cover

    async def pull(self, inst: int, owner: str, repo: str, number: int) -> dict[str, Any]:
        return await self.rest(inst, "GET", f"/repos/{owner}/{repo}/pulls/{number}")

    async def commit(self, inst: int, owner: str, repo: str, sha: str) -> dict[str, Any]:
        return await self.rest(inst, "GET", f"/repos/{owner}/{repo}/commits/{sha}")

    async def branch(self, inst: int, owner: str, repo: str, name: str) -> dict[str, Any]:
        return await self.rest(inst, "GET", f"/repos/{owner}/{repo}/branches/{name}")

    async def comment(self, inst: int, owner: str, repo: str, number: int,
                      body: str) -> dict[str, Any]:
        return await self.rest(inst, "POST", f"/repos/{owner}/{repo}/issues/{number}/comments",
                               ok=(201,), json={"body": body})

    async def create_check_run(self, inst: int, owner: str, repo: str,
                               body: dict[str, Any]) -> dict[str, Any]:
        return await self.rest(inst, "POST", f"/repos/{owner}/{repo}/check-runs", ok=(201,),
                               json=body)

    async def update_check_run(self, inst: int, owner: str, repo: str, run_id: int,
                               body: dict[str, Any]) -> dict[str, Any]:
        return await self.rest(inst, "PATCH", f"/repos/{owner}/{repo}/check-runs/{run_id}",
                               json=body)
