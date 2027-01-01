"""Route registry: each handler declares the OpenAPI ``operationId`` it implements.

Requests are matched against every operation of the GHES 3.16 description (the packaged
operation index), not only the implemented ones, so a request for an operation the emulator
lacks is recognised as that operation and answered with 501 instead of being swallowed by a
greedy implemented route (``/commits/{ref}`` vs ``/commits/{ref}/status``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mockyard_emulators.ghes.rest.core import ApiResponse, Ctx

Handler = Callable[["Ctx"], Awaitable["ApiResponse"]]

GREEDY_PARAMS = frozenset({"path", "ref", "legacy_ref", "branch", "basehead"})
"""Path parameters whose values may contain ``/`` (file paths, ref names, ``a...b``)."""

OPERATIONS_RESOURCE = "operations-3.16.json"


@dataclass(frozen=True)
class SpecOperation:
    method: str
    path: str
    operation_id: str
    docs_url: str


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    operation_id: str
    handler: Handler
    also: tuple[str, ...] = ()
    """Extra path templates answered by the same operation (``/contents`` for the root)."""


@dataclass
class RouteTable:
    """Collects routes in one module: ``@routes.op("GET", "/meta", "meta/get")``."""

    routes: list[Route] = field(default_factory=list)

    def op(
        self, method: str, path: str, operation_id: str, *, also: tuple[str, ...] = ()
    ) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            self.routes.append(Route(method.upper(), path, operation_id, fn, also))
            return fn

        return deco


def compile_template(path: str) -> tuple[re.Pattern[str], int]:
    """Template -> (regex, number of literal segments)."""
    parts = []
    literals = 0
    for seg in path.strip("/").split("/"):
        pieces = re.split(r"(\{[^}]+\})", seg)
        out = ""
        literal_seg = True
        for piece in pieces:
            if piece.startswith("{") and piece.endswith("}"):
                name = piece[1:-1]
                literal_seg = False
                pat = ".+" if name in GREEDY_PARAMS else "[^/]+"
                out += f"(?P<{re.sub(r'[^A-Za-z0-9_]', '_', name)}>{pat})"
            else:
                out += re.escape(piece)
        literals += literal_seg
        parts.append(out)
    return re.compile("^/" + "/".join(parts) + "$" if parts != [""] else "^/$"), literals


@cache
def spec_operations() -> tuple[str, dict[str, Any], tuple[SpecOperation, ...]]:
    raw = json.loads(
        resources.files("mockyard_emulators.ghes.data").joinpath(OPERATIONS_RESOURCE).read_text()
    )
    prefix = raw["docs_prefix"]
    ops = tuple(
        SpecOperation(m.upper(), p, oid, prefix + docs if docs else "")
        for m, p, oid, docs in raw["operations"]
    )
    return prefix, raw["source"], ops


@dataclass(frozen=True)
class Match:
    operation_id: str | None
    route: Route | None
    params: dict[str, str]
    docs_url: str
    method_mismatch: bool = False


class Registry:
    def __init__(self, routes: list[Route]) -> None:
        self.routes = routes
        self.by_id = {r.operation_id: r for r in routes}
        if len(self.by_id) != len(routes):
            raise ValueError("an operationId is registered twice")
        prefix, self.source, spec = spec_operations()
        self.docs_root = prefix.split("/rest/")[0] + "/rest"
        known = {(o.method, o.path): o for o in spec}
        self._spec = {o.operation_id: o for o in spec}
        candidates: list[tuple[str, str, str, Route | None]] = []
        for o in spec:
            candidates.append((o.method, o.path, o.operation_id, self.by_id.get(o.operation_id)))
        for r in routes:
            spec_op = known.get((r.method, r.path))
            if spec_op is None or spec_op.operation_id != r.operation_id:
                raise ValueError(f"{r.method} {r.path} is not {r.operation_id} in the description")
            for extra in r.also:
                candidates.append((r.method, extra, r.operation_id, r))
        self._compiled = [
            (method, *compile_template(path), oid, route)
            for method, path, oid, route in candidates
        ]

    def docs_url(self, operation_id: str | None) -> str:
        if operation_id and operation_id in self._spec and self._spec[operation_id].docs_url:
            return self._spec[operation_id].docs_url
        return self.docs_root

    def operations(self) -> list[Route]:
        return sorted(self.routes, key=lambda r: (r.path, r.method))

    def match(self, method: str, path: str) -> Match | None:
        method = "GET" if method == "HEAD" else method
        best: tuple[int, int, str, Route | None, dict[str, str]] | None = None
        other_method = False
        for m, regex, literals, oid, route in self._compiled:
            hit = regex.match(path)
            if not hit:
                continue
            if m != method:
                other_method = True
                continue
            score = (literals, 1 if route else 0)
            if best is None or score > best[:2]:
                best = (*score, oid, route, hit.groupdict())
        if best is None:
            if other_method:
                return Match(None, None, {}, self.docs_root, method_mismatch=True)
            return None
        _, _, oid, route, params = best
        return Match(oid, route, params, self.docs_url(oid))
