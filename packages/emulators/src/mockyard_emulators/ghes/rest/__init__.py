"""REST API under ``/api/v3``. :func:`build_registry` lists every implemented operation."""

from __future__ import annotations

from mockyard_emulators.ghes.rest import (
    apps,
    checks,
    contents,
    gitdata,
    hooks,
    labels,
    meta,
    protection,
    pullcommits,
    pulls,
    releases,
    repos,
    reviews,
)
from mockyard_emulators.ghes.rest.registry import Registry, Route

MODULES = (meta, repos, contents, gitdata, pulls, apps, checks, labels, pullcommits, releases,
           protection, reviews, hooks)


def all_routes() -> list[Route]:
    return [r for m in MODULES for r in m.routes.routes]


def build_registry() -> Registry:
    return Registry(all_routes())


def implemented_operations() -> list[tuple[str, str, str]]:
    """``(method, path, operationId)`` of every implemented operation, sorted."""
    return sorted((r.method, r.path, r.operation_id) for r in all_routes())
