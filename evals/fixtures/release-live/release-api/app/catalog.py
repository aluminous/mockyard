"""Client for the platform team's service catalog.

Before a release is allowed to deploy, release-api asks the catalog whether the component is
registered, who owns it and whether deploys are open (the catalog's change-freeze switch).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

CATALOG_URL = os.environ.get("CATALOG_URL", "https://catalog.platform.corp.example")
CATALOG_TOKEN = os.environ.get("CATALOG_TOKEN", "")
TIMEOUT = float(os.environ.get("CATALOG_TIMEOUT", "5"))


class CatalogError(Exception):
    """The release must not go ahead (unknown component, frozen, deprecated, or no answer)."""


@dataclass
class Component:
    name: str
    team: str
    lifecycle: str
    deploys_open: bool
    freeze_reason: str | None


async def lookup(client: httpx.AsyncClient, repo: str) -> Component:
    """GET /api/v2/components/{owner}/{name}?include=owner,deploy for the GitHub repository
    `owner/name` that is being released."""
    owner, _, name = repo.partition("/")
    try:
        resp = await client.get(
            f"{CATALOG_URL}/api/v2/components/{owner}/{name}",
            params={"include": "owner,deploy"},
            headers={"Authorization": f"Bearer {CATALOG_TOKEN}",
                     "Accept": "application/json",
                     "X-Catalog-Client": "release-api"},
            timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise CatalogError(f"catalog unreachable at {CATALOG_URL}: "
                           f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code == 404:
        raise CatalogError(f"{repo} is not registered in the service catalog")
    if resp.status_code != 200:
        raise CatalogError(f"catalog answered {resp.status_code} for {repo}: {resp.text[:200]}")
    try:
        data = resp.json()["component"]
        component = Component(
            name=data["name"],
            team=data["owner"]["team"],
            lifecycle=data["lifecycle"],
            deploys_open=bool(data["deploy"]["open"]),
            freeze_reason=data["deploy"].get("freezeReason"),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise CatalogError(f"unexpected catalog answer for {repo}: {exc!r}") from exc
    if component.lifecycle == "deprecated":
        raise CatalogError(f"{component.name} is deprecated in the catalog")
    if not component.deploys_open:
        raise CatalogError(f"deploys of {component.name} are frozen: "
                           f"{component.freeze_reason or 'no reason given'}")
    return component
