"""Organization and repository webhooks (``/orgs/{org}/hooks``, ``/repos/{o}/{r}/hooks``).

Declared in ``ghes.yaml`` (``organizations[].hooks``, ``repositories[].hooks``; seeded on every
reset) or created through the API. Deliveries reuse the App webhook machinery of
:mod:`mockyard_emulators.ghes.webhooks` (queue per hook, one attempt, ``webhook_timeout``,
delivery log, redelivery with the same GUID); the differences are the target headers
(``X-GitHub-Hook-Installation-Target-Type: organization|repository``, target id the org or
repository id), no ``installation`` in payloads, event selection by ``events`` (``*``: every
event), and that ``check_run`` reaches hooks only as ``created``/``completed`` and
``check_suite`` only as ``completed`` (the description's x-webhooks text). A ``ping`` is sent
when a hook is created through the API (the description: "occurs when you create a new
webhook") and on ``POST .../pings``. ``insecure_ssl`` is stored only (no TLS).
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mockyard_emulators.core import entity_path
from mockyard_emulators.core.journal import MIN_SECRET_LEN

if TYPE_CHECKING:
    from mockyard_emulators.ghes.config import GhesConfig
    from mockyard_emulators.ghes.identity import Identity
    from mockyard_emulators.ghes.repos import RepoMeta
    from mockyard_emulators.ghes.rest.render import Renderer
    from mockyard_emulators.ghes.service import GhesService

HOOK_ONLY_ACTIONS = {"check_run": {"created", "completed"}, "check_suite": {"completed"}}
"""Events that org and repository webhooks get only for some actions."""


class WebhookConfig(BaseModel):
    """A declared organization or repository webhook."""

    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    """Default: the next free id (1, 2, ... over all declared and created hooks)."""
    url: str
    content_type: Literal["json", "form"] = "form"
    """Default `form`, as the description says for `webhook-config-content-type`."""
    secret: str | None = None
    insecure_ssl: Literal["0", "1"] = "0"
    events: list[str] = Field(default_factory=lambda: ["push"])
    active: bool = True

    @field_validator("events")
    @classmethod
    def _events(cls, v: list[str]) -> list[str]:
        from mockyard_emulators.ghes.config import APP_EVENTS, GITHUB_EVENTS

        unknown = sorted(set(v) - APP_EVENTS - GITHUB_EVENTS - {"*"})
        if unknown:
            raise ValueError(f"unknown webhook events {unknown}")
        return v


@dataclass
class Hook:
    id: int
    scope: Literal["organization", "repository"]
    owner: str
    """The organization login, or the repository owner."""
    target_id: int
    """The organization id or the repository id."""
    url: str
    content_type: str = "json"
    secret: str | None = None
    insecure_ssl: str = "0"
    events: list[str] = field(default_factory=lambda: ["push"])
    active: bool = True
    created_at: str = ""
    updated_at: str = ""
    last_response: dict[str, Any] = field(
        default_factory=lambda: {"code": None, "status": "unused", "message": None})

    @property
    def repo_id(self) -> int | None:
        return self.target_id if self.scope == "repository" else None

    def wants(self, event: str, action: str | None) -> bool:
        if not self.active or not self.url:
            return False
        if event not in self.events and "*" not in self.events:
            return False
        allowed = HOOK_ONLY_ACTIONS.get(event)
        return allowed is None or action in allowed

    def config(self) -> dict[str, Any]:
        """``webhook-config`` (the secret masked, as GitHub answers)."""
        out: dict[str, Any] = {"content_type": self.content_type,
                               "insecure_ssl": self.insecure_ssl, "url": self.url}
        if self.secret:
            out["secret"] = "********"
        return out


class RepoHookService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.hooks: dict[int, Hook] = {}
        self._ids: itertools.count = itertools.count(1)

    # -------------------------------------------------------------------- lifecycle

    def reset(self, config: GhesConfig) -> None:
        """The configured hooks only (called by the reset after repositories exist)."""
        self.hooks = {}
        declared: list[tuple[str, str, int, WebhookConfig]] = []
        for org in config.organizations:
            acct = self.svc.account(org.login)
            if acct is not None:
                declared += [("organization", acct.login, acct.id, h) for h in org.hooks]
        for rc in config.repositories:
            repo = self.svc.store.get(rc.owner, rc.name)
            if repo is not None:
                declared += [("repository", repo.owner, repo.id, h) for h in rc.hooks]
        used = {h.id for *_, h in declared if h.id is not None}
        free = (n for n in itertools.count(1) if n not in used)
        for scope, owner, target, h in declared:
            hook = Hook(h.id if h.id is not None else next(free), scope, owner,  # type: ignore[arg-type]
                        target, h.url, h.content_type, h.secret, h.insecure_ssl, list(h.events),
                        h.active, self.svc.clock(), self.svc.clock())
            self.hooks[hook.id] = hook
            if hook.secret:
                self._secret(hook)
        start = max([0, *self.hooks]) + 1
        self._ids = (n for n in itertools.count(start) if n not in self.hooks)  # type: ignore[assignment]
        for hook in self.hooks.values():
            self._emit(hook, "configured", None)

    def drop_repo(self, repo: RepoMeta) -> None:
        for hook in [h for h in self.hooks.values() if h.repo_id == repo.id]:
            self.delete(hook, None)

    # ---------------------------------------------------------------------- lookups

    def for_repo(self, repo: RepoMeta) -> list[Hook]:
        """Repository hooks of ``repo``, then org hooks of its owner (by id)."""
        owner = self.svc.account(repo.owner)
        org_id = owner.id if owner is not None and owner.type == "Organization" else None
        return sorted((h for h in self.hooks.values()
                       if h.repo_id == repo.id or (h.scope == "organization"
                                                   and h.target_id == org_id)),
                      key=lambda h: (h.scope != "repository", h.id))

    def of(self, scope: str, target_id: int) -> list[Hook]:
        return sorted((h for h in self.hooks.values()
                       if h.scope == scope and h.target_id == target_id), key=lambda h: h.id)

    def get(self, scope: str, target_id: int, hook_id: int) -> Hook | None:
        hook = self.hooks.get(hook_id)
        if hook is None or hook.scope != scope or hook.target_id != target_id:
            return None
        return hook

    # ---------------------------------------------------------------------- changes

    def create(self, scope: Literal["organization", "repository"], owner: str, target_id: int,
               cfg: WebhookConfig, identity: Identity | None) -> Hook:
        now = self.svc.clock()
        hook = Hook(next(self._ids), scope, owner, target_id, cfg.url, cfg.content_type,
                    cfg.secret, cfg.insecure_ssl, list(cfg.events), cfg.active, now, now)
        self.hooks[hook.id] = hook
        if hook.secret:
            self._secret(hook)
        self._emit(hook, "created", identity)
        return hook

    def changed(self, hook: Hook, identity: Identity | None) -> None:
        hook.updated_at = self.svc.clock()
        if hook.secret:
            self._secret(hook)
        self._emit(hook, "updated", identity)

    def delete(self, hook: Hook, identity: Identity | None) -> None:
        self.hooks.pop(hook.id, None)
        self.svc.sink.emit("ghes.hook.deleted", {"id": hook.id, "scope": hook.scope,
                                                 "actor": identity.to_event() if identity
                                                 else None},
                           entity=entity_path("ghes", "hooks", hook.id), deleted=True)

    def _secret(self, hook: Hook) -> None:
        """Redact the secret in the journal (the journal only takes secrets of 4+ characters;
        a shorter one is still masked in every entity and API answer)."""
        if hook.secret and len(hook.secret) >= MIN_SECRET_LEN:
            self.svc.sink.register_secret(hook.secret)

    def note_response(self, hook: Hook, code: int, status: str) -> None:
        """After each delivery attempt (``last_response`` of the hook object)."""
        hook.last_response = {"code": code or None, "status": "active" if 200 <= code < 300
                              else "failed", "message": status}

    def _emit(self, hook: Hook, action: str, identity: Identity | None) -> None:
        self.svc.sink.emit(
            f"ghes.hook.{action}",
            {"id": hook.id, "scope": hook.scope, "owner": hook.owner,
             "actor": identity.to_event() if identity else None},
            entity=entity_path("ghes", "hooks", hook.id),
            state=self.state(hook),
        )

    def state(self, hook: Hook) -> dict[str, Any]:
        """The ``ghes/hooks/<id>`` entity (secret masked)."""
        target = hook.owner
        if hook.scope == "repository":
            repo = next((r for r in self.svc.store.all() if r.id == hook.target_id), None)
            target = repo.full_name if repo else hook.owner
        return {"id": hook.id, "scope": hook.scope, "target": target, "active": hook.active,
                "events": list(hook.events), "config": hook.config(),
                "created_at": hook.created_at, "updated_at": hook.updated_at}

    # ---------------------------------------------------------------------- render

    def base_url(self, r: Renderer, hook: Hook) -> str:
        if hook.scope == "organization":
            return f"{r.u.api}/orgs/{hook.owner}/hooks/{hook.id}"
        repo = next((x for x in self.svc.store.all() if x.id == hook.target_id), None)
        base = r.u.repo_api(repo) if repo else f"{r.u.api}/repos/{hook.owner}/-"
        return f"{base}/hooks/{hook.id}"

    def render(self, r: Renderer, hook: Hook) -> dict[str, Any]:
        """``hook`` (repository) or ``org-hook``."""
        url = self.base_url(r, hook)
        out: dict[str, Any] = {
            "type": "Organization" if hook.scope == "organization" else "Repository",
            "id": hook.id,
            "name": "web",
            "active": hook.active,
            "events": list(hook.events),
            "config": hook.config(),
            "updated_at": hook.updated_at,
            "created_at": hook.created_at,
            "url": url,
            "ping_url": f"{url}/pings",
            "deliveries_url": f"{url}/deliveries",
        }
        if hook.scope == "repository":
            out["test_url"] = f"{url}/test"
            out["last_response"] = dict(hook.last_response)
        return out
