"""Request context, responses, errors, pagination and media types shared by REST handlers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from starlette.requests import Request

from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.repos import RepoMeta
from mockyard_emulators.ghes.rest.registry import Match
from mockyard_emulators.ghes.rest.render import Renderer, Urls
from mockyard_emulators.ghes.service import GhesService, ServiceError

DEFAULT_PER_PAGE = 30
MAX_PER_PAGE = 100

_MEDIA_RE = re.compile(
    r"application/vnd\.github(?:\.(?P<version>v3|v4))?(?:\.(?P<param>[a-z-]+))?(?:\+(?P<fmt>[a-z]+))?"
)


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        errors: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.errors = errors
        self.headers = headers or {}


def not_found(message: str = "Not Found") -> ApiError:
    return ApiError(404, message)


def validation(errors: list[dict[str, Any]], message: str = "Validation Failed") -> ApiError:
    return ApiError(422, message, errors=errors)


def invalid_request(text: str) -> ApiError:
    return ApiError(422, f"Invalid request.\n\n{text}")


@dataclass
class ApiResponse:
    body: Any = None
    status: int = 200
    raw: bytes | None = None
    content_type: str = "application/json; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    link: str | None = None


@dataclass(frozen=True)
class MediaType:
    param: str | None
    format: str | None

    def header(self) -> str:
        parts = ["github.v3"]
        if self.param:
            parts.append(f"param={self.param}")
        if self.format:
            parts.append(f"format={self.format}")
        return "; ".join(parts)


def parse_accept(accept: str | None) -> MediaType:
    """``application/vnd.github.raw+json`` -> param raw, format json. Default: json."""
    for item in (accept or "").split(","):
        m = _MEDIA_RE.search(item.strip())
        if m and m["param"]:
            fmt = m["fmt"]
            return MediaType(m["param"], fmt)
    return MediaType(None, "json")


@dataclass
class Ctx:
    request: Request
    service: GhesService
    identity: Identity
    match: Match
    request_id: str
    urls: Urls
    media: MediaType
    path: str
    """Request path below the emulator's mount point (``/api/v3/...``; on ``api.<host>``
    without that prefix)."""
    rate: RateState | None = None
    _body: Any = None

    @property
    def here(self) -> str:
        """This request's URL without its query, in the form the request used (Link headers)."""
        if self.urls.api_host:
            return f"{self.urls.api}{self.path}"
        return f"{self.urls.web}{self.path}"

    @property
    def params(self) -> dict[str, str]:
        return self.match.params

    @property
    def render(self) -> Renderer:
        return Renderer(self.service, self.urls)

    @property
    def query(self) -> Any:
        return self.request.query_params

    # ------------------------------------------------------------------------ helpers

    def require_auth(self) -> Identity:
        if not self.identity.authenticated:
            raise ApiError(401, "Requires authentication")
        return self.identity

    def repo(
        self, *, write: bool = False, permission: str | tuple[str, ...] = "contents"
    ) -> RepoMeta:
        repo = self.service.store.get(self.params["owner"], self.params["repo"])
        if repo is None or not self.service.can_read(repo, self.identity):
            raise not_found()
        if write:
            if not self.identity.authenticated:
                raise ApiError(401, "Requires authentication")
            if not self.service.can_write(repo, self.identity, permission):
                if self.identity.kind == "installation":
                    raise ApiError(403, "Resource not accessible by integration")
                raise ApiError(403, "Resource not accessible by personal access token")
        return repo

    def require_app(self) -> Any:
        """The App authenticated by a JWT (``AppState``)."""
        if self.identity.kind != "app" or self.identity.app_id is None:
            raise ApiError(
                401,
                "A JSON web token could not be decoded",
            )
        return self.service.apps.apps[self.identity.app_id]

    def require_installation(self) -> Identity:
        if self.identity.kind != "installation":
            raise ApiError(403, "This endpoint requires you to be authenticated as an "
                                "installation.")
        return self.identity

    def int_param(self, name: str) -> int:
        try:
            return int(self.params[name])
        except ValueError:
            raise not_found() from None

    async def json(self, *, required: bool = True) -> dict[str, Any]:
        if self._body is not None:
            return self._body
        raw = await self.request.body()
        if not raw.strip():
            if required:
                raise ApiError(400, "Problems parsing JSON")
            self._body = {}
            return self._body
        try:
            body = json.loads(raw)
        except ValueError:
            raise ApiError(400, "Problems parsing JSON") from None
        if not isinstance(body, dict):
            raise ApiError(400, "Body should be a JSON object")
        self._body = body
        return body

    def query_bool(self, name: str) -> bool | None:
        raw = self.query.get(name)
        if raw is None:
            return None
        return raw.lower() in ("1", "true", "yes")

    def page(self) -> tuple[int, int]:
        def num(name: str, default: int) -> int:
            raw = self.query.get(name)
            try:
                value = int(raw) if raw is not None else default
            except ValueError:
                value = default
            return value

        per_page = num("per_page", DEFAULT_PER_PAGE)
        if per_page < 1:
            per_page = DEFAULT_PER_PAGE
        per_page = min(per_page, MAX_PER_PAGE)
        page = max(num("page", 1), 1)
        return per_page, page

    def link_header(self, page: int, per_page: int, total: int) -> str | None:
        """RFC 5988 links in GitHub's order: prev, next, last, first."""
        last = max((total + per_page - 1) // per_page, 1)
        if total <= per_page and page == 1:
            return None
        base = self.here
        params = [(k, v) for k, v in self.request.query_params.multi_items() if k != "page"]

        def url(n: int) -> str:
            return f"{base}?{urlencode([*params, ('page', str(n))])}"

        links = []
        if page > 1:
            links.append(f'<{url(min(page - 1, last))}>; rel="prev"')
        if page < last:
            links.append(f'<{url(page + 1)}>; rel="next"')
            links.append(f'<{url(last)}>; rel="last"')
        if page > 1:
            links.append(f'<{url(1)}>; rel="first"')
        return ", ".join(links) or None

    def paginate(self, items: list[Any]) -> tuple[list[Any], str | None]:
        per_page, page = self.page()
        start = (page - 1) * per_page
        return items[start : start + per_page], self.link_header(page, per_page, len(items))


@dataclass
class RateState:
    limit: int
    used: int
    reset: int
    resource: str = "core"

    @property
    def remaining(self) -> int:
        return max(self.limit - self.used, 0)

    def as_dict(self) -> dict[str, int]:
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
            "reset": self.reset,
        }


class RateLimiter:
    """Per-identity hourly windows (authenticated: configured limit; anonymous: 60)."""

    WINDOW = 3600

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._windows: dict[str, RateState] = {}

    def reset(self) -> None:
        self._windows.clear()

    def state(self, key: str, authenticated: bool, now: float) -> RateState:
        st = self._windows.get(key)
        if st is None or now >= st.reset:
            st = RateState(self.limit if authenticated else 60, 0, int(now) + self.WINDOW)
            self._windows[key] = st
        return st


def service_error(exc: ServiceError) -> ApiError:
    return ApiError(exc.status, exc.message, errors=exc.errors)
