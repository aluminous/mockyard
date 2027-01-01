"""``config/ghes.yaml``: enterprise, users, organizations, repositories (+ ``apps`` for M5b).

Seed trees and seed bundles live under ``config/ghes/`` and are referenced relative to it
(``seed: repos/acme/app`` is ``config/ghes/repos/acme/app/``; ``seed_bundle: app.bundle`` is
``config/ghes/app.bundle``). A repository with ``source:`` (a real git repository, with
``refs:`` patterns) is seeded from the bundle Mockyard writes to
``config/ghes/source-bundles/<owner>/<name>.bundle`` (:func:`source_bundle_rel`) from the lock
and the fetch cache (docs/ghes.md, "Seeding from a source repository").
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from mockyard_emulators.ghes.protection import BranchProtection
from mockyard_emulators.ghes.repohooks import WebhookConfig

DEFAULT_VERSION = "3.16.0"
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
SEED_DATE = "2026-01-01T00:00:00Z"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Enterprise(_Model):
    slug: str = "mockyard"
    hostname: str = "ghes.mockyard.local"
    subdomain_isolation: bool = False
    """Which URL form responses carry: raw files and avatars on ``raw.<hostname>`` and
    ``avatars.<hostname>`` (true) or under ``/raw`` and ``/avatars`` (false). The subdomain
    names are answered either way (ghes/isolation.py)."""


class Token(_Model):
    value: str = Field(min_length=4)
    scopes: list[str] = Field(default_factory=lambda: ["repo", "admin:org", "user", "workflow"])


class User(_Model):
    login: str
    id: int | None = None
    name: str | None = None
    email: str | None = None
    site_admin: bool = False
    tokens: list[Token | str] = Field(default_factory=list)
    created_at: str = SEED_DATE

    @field_validator("login")
    @classmethod
    def _login(cls, v: str) -> str:
        if not LOGIN_RE.match(v):
            raise ValueError(f"invalid login {v!r}")
        return v

    def token_objects(self) -> list[Token]:
        return [t if isinstance(t, Token) else Token(value=t) for t in self.tokens]


class Organization(_Model):
    login: str
    id: int | None = None
    name: str | None = None
    description: str | None = None
    members: list[str] | None = None
    """Logins that can see the org's private repositories. ``None``: every authenticated user."""
    default_branch: str = "main"
    created_at: str = SEED_DATE
    admins: list[str] = Field(default_factory=list)
    """Organization owners: admins of every repository of the org (branch protection)."""
    hooks: list[WebhookConfig] = Field(default_factory=list)
    """Organization webhooks (``/orgs/{org}/hooks``)."""

    @field_validator("login")
    @classmethod
    def _login(cls, v: str) -> str:
        if not LOGIN_RE.match(v):
            raise ValueError(f"invalid organization login {v!r}")
        return v


SOURCE_BUNDLE_DIR = "source-bundles"
"""Under ``config/ghes/``: the generated bundles of ``source:`` repositories."""


def source_bundle_rel(owner: str, name: str) -> str:
    """Path of a ``source:`` repository's generated bundle, relative to ``config/ghes/``."""
    return f"{SOURCE_BUNDLE_DIR}/{owner}/{name}.bundle"


def is_remote_source(source: str) -> bool:
    """A URL (``https://...``, ``ssh://...``, ``file://...``) or git's scp-like form
    (``[user@]host:path``, no slash before the first colon); anything else is a local path."""
    if "://" in source:
        return True
    head, sep, _ = source.partition(":")
    return bool(sep) and "/" not in head and len(head) > 1


def resolve_source(source: str, base_dir: Path) -> str:
    """The location git is given: a remote source as written; a local path made absolute
    (``~`` expanded, relative to ``base_dir``, the folder holding ``ghes.yaml``)."""
    if is_remote_source(source):
        return source
    path = Path(source).expanduser()
    return str((path if path.is_absolute() else base_dir / path).resolve())


def _compile(pattern: str, where: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid regular expression {pattern!r} in {where}: {exc}") from None


class RefPatterns(_Model):
    """Which refs of a ``source:`` repository exist in the emulator: Python regular
    expressions, each matched against the whole short name (``main``, ``release/1.x``,
    ``v1.2.0``; no ``refs/heads/`` or ``refs/tags/`` prefix)."""

    branches: list[str] = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    unpinned: list[str] = Field(default_factory=list)
    """Branches (also matched by ``branches``) that follow the source's tip at fetch time."""

    @model_validator(mode="after")
    def _patterns(self) -> RefPatterns:
        for key in ("branches", "tags", "unpinned"):
            for p in getattr(self, key):
                _compile(p, f"refs.{key}")
        return self

    @staticmethod
    def _match(patterns: list[str], name: str) -> bool:
        return any(re.fullmatch(p, name) for p in patterns)

    def branch(self, name: str) -> bool:
        return self._match(self.branches, name)

    def tag(self, name: str) -> bool:
        return self._match(self.tags, name)

    def is_unpinned(self, name: str) -> bool:
        return self._match(self.unpinned, name)


class Repository(_Model):
    owner: str
    name: str
    private: bool = False
    visibility: Literal["public", "private", "internal"] | None = None
    default_branch: str = "main"
    description: str | None = None
    homepage: str | None = None
    topics: list[str] = Field(default_factory=list)
    seed: str | None = None
    """Directory under ``config/ghes/`` whose files become the initial commit."""
    seed_bundle: str | None = None
    """A ``git bundle`` file under ``config/ghes/``: its branches and tags, with history."""
    source: str | None = None
    """A git repository (URL, or a local path relative to the folder holding ``ghes.yaml``)
    whose ``refs`` are locked, fetched by the host and seeded from a generated bundle."""
    refs: RefPatterns | None = None
    """With ``source``: the branches and tags (regular expressions) taken from it."""
    seed_message: str = "Initial commit"
    branches: list[str] = Field(default_factory=list)
    """Extra branches created at the seed commit."""
    created_at: str = SEED_DATE
    admins: list[str] = Field(default_factory=list)
    """Users with admin permission on this repository (branch protection, its bypass)."""
    protection: dict[str, BranchProtection] = Field(default_factory=dict)
    """Branch name -> classic branch protection (the ``PUT .../protection`` body)."""
    hooks: list[WebhookConfig] = Field(default_factory=list)
    """Repository webhooks (``/repos/{owner}/{repo}/hooks``)."""

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v) or v in {".", ".."} or v.endswith(".git"):
            raise ValueError(f"invalid repository name {v!r}")
        return v

    @field_validator("seed", "seed_bundle")
    @classmethod
    def _seed(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is None:
            return v
        p = Path(v)
        if not v or p.is_absolute() or ".." in p.parts:
            raise ValueError(f"{info.field_name} must be a relative path inside config/ghes/")
        return v

    @field_validator("source")
    @classmethod
    def _source(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.strip() or v != v.strip() or v.startswith("-") or "\n" in v:
            raise ValueError(f"invalid source {v!r}")
        if "://" in v:
            try:
                parts = urlsplit(v)
                password = parts.password
            except ValueError as exc:
                raise ValueError(f"invalid source URL: {exc}") from None
            if password is not None:
                raise ValueError(
                    "source must not embed a password (user:password@...): leave credentials "
                    "to git's own credential helpers or SSH keys"
                )
        return v

    @model_validator(mode="after")
    def _visibility(self) -> Repository:
        if self.visibility is None:
            self.visibility = "private" if self.private else "public"
        self.private = self.visibility != "public"
        name = f"repository {self.owner}/{self.name}"
        if self.seed_bundle is not None:
            if self.seed is not None:
                raise ValueError(f"{name}: seed and seed_bundle are mutually exclusive")
            for key in ("seed_message", "branches"):
                if key in self.model_fields_set:
                    raise ValueError(
                        f"{name}: {key} cannot be used with seed_bundle (the bundle defines "
                        "the commits and refs)"
                    )
        if self.refs is not None and self.source is None:
            raise ValueError(f"{name}: refs needs source")
        if self.source is not None:
            if self.seed is not None or self.seed_bundle is not None:
                raise ValueError(f"{name}: source cannot be combined with seed or seed_bundle")
            for key in ("seed_message", "branches"):
                if key in self.model_fields_set:
                    raise ValueError(
                        f"{name}: {key} cannot be used with source (refs selects the branches)"
                    )
            if self.refs is None:
                raise ValueError(f"{name}: source needs refs (at least one branch pattern)")
            if not self.refs.branch(self.default_branch):
                raise ValueError(
                    f"{name}: default_branch {self.default_branch!r} is not matched by any "
                    f"refs.branches pattern ({', '.join(self.refs.branches)})"
                )
        return self


PermissionLevel = Literal["read", "write", "admin"]

APP_EVENTS = frozenset(
    {"push", "create", "delete", "pull_request", "issue_comment", "installation",
     "check_run", "check_suite", "status", "pull_request_review", "release"}
)
"""Events the emulator can deliver (``installation`` and ``ping`` only on demand)."""

GITHUB_EVENTS = frozenset({
    "branch_protection_configuration", "branch_protection_rule", "check_run", "check_suite",
    "code_scanning_alert", "commit_comment", "create", "custom_property",
    "custom_property_values", "delete", "dependabot_alert", "deploy_key", "deployment",
    "deployment_protection_rule", "deployment_review", "deployment_status", "discussion",
    "discussion_comment", "fork", "github_app_authorization", "gollum", "installation",
    "installation_repositories", "installation_target", "issue_comment", "issue_dependencies",
    "issues", "label", "marketplace_purchase", "member", "membership", "merge_group", "meta",
    "milestone", "org_block", "organization", "package", "page_build",
    "personal_access_token_request", "ping", "project", "project_card", "project_column",
    "projects_v2", "projects_v2_item", "projects_v2_status_update", "public", "pull_request",
    "pull_request_review", "pull_request_review_comment", "pull_request_review_thread", "push",
    "registry_package", "release", "repository", "repository_advisory", "repository_dispatch",
    "repository_import", "repository_ruleset", "repository_vulnerability_alert",
    "secret_scanning_alert", "secret_scanning_alert_location", "secret_scanning_scan",
    "security_advisory", "security_and_analysis", "sponsorship", "star", "status", "sub_issues",
    "team", "team_add", "watch", "workflow_dispatch", "workflow_job", "workflow_run",
})
"""GitHub's webhook event names (docs.github.com, "Webhook events and payloads"; FIDELITY:
assumed). An App may declare any of them, as real App definitions do; those outside
``APP_EVENTS`` are accepted and never sent (``events_never_sent``)."""


def events_never_sent(apps: list[App]) -> dict[str, list[str]]:
    """App slug -> the events it declares that the emulator never sends."""
    out = {a.slug: sorted(set(a.events) - APP_EVENTS - {"ping"}) for a in apps}
    return {slug: events for slug, events in out.items() if events}


class AppInstallation(_Model):
    id: int
    account: str
    """An organization or user login, or the enterprise slug (an enterprise installation)."""
    repository_selection: Literal["all", "selected"] = "all"
    repositories: list[str] = Field(default_factory=list)
    """``owner/name`` (or ``name`` for the account's own repositories) when ``selected``."""
    created_at: str = SEED_DATE

    @model_validator(mode="after")
    def _selection(self) -> AppInstallation:
        if self.repository_selection == "all" and self.repositories:
            raise ValueError(
                f"installation {self.id}: repositories given but repository_selection is all"
            )
        return self


class AppWebhook(_Model):
    url: str | None = None
    secret: str | None = None
    content_type: Literal["json", "form"] = "json"
    active: bool = True
    insecure_ssl: Literal["0", "1"] = "0"


class App(_Model):
    """A GitHub App: JWT authentication, installations, installation tokens, webhooks."""

    id: int
    slug: str
    name: str | None = None
    description: str = ""
    owner: str
    """An organization login, or the enterprise slug for an enterprise-owned app."""
    client_id: str | None = None
    webhook: AppWebhook = Field(default_factory=AppWebhook)
    hook_id: int | None = None
    """``X-GitHub-Hook-ID`` of the app's webhook. Default: derived from the app id."""
    events: list[str] = Field(default_factory=list)
    permissions: dict[str, PermissionLevel] = Field(
        default_factory=lambda: {"metadata": "read", "contents": "write",
                                 "pull_requests": "write", "issues": "write"}
    )
    public_key: str | None = None
    """PEM public key (inline, or a path relative to ``config/ghes/``) for ``auth.strict``."""
    installations: list[AppInstallation] = Field(default_factory=list)
    created_at: str = SEED_DATE

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9][a-z0-9-]{0,33}$", v):
            raise ValueError(f"invalid app slug {v!r}")
        return v

    @field_validator("events")
    @classmethod
    def _events(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - APP_EVENTS - GITHUB_EVENTS)
        if unknown:
            raise ValueError(f"unknown webhook events {unknown}: not GitHub webhook event "
                             f"names; the emulator sends {sorted(APP_EVENTS)}")
        return v

    def effective_client_id(self) -> str:
        return self.client_id or f"Iv1.{self.id:016x}"


class Auth(_Model):
    strict: bool = False
    """Verify App JWT signatures (RS256) against each app's ``public_key``."""


class Pulls(_Model):
    mergeable_null_first: bool = False
    """Report ``mergeable: null`` on the first GET after a change (as while GitHub computes)."""
    update_branch_delay: float = Field(default=0.0, ge=0)
    """Seconds between ``update-branch``'s 202 and the merge into the head (0: before it)."""


class Labels(_Model):
    defaults: bool = True
    """Give every repository GitHub's default labels (bug, documentation, ...)."""


class RateLimit(_Model):
    enabled: bool = True
    limit: int = 5000


class GhesConfig(_Model):
    enterprise: Enterprise = Field(default_factory=Enterprise)
    version: str = DEFAULT_VERSION
    external_url: str | None = None
    """Base URL used in API responses (``http://ghes.example``). Default: from the request."""
    default_user: str | None = None
    """Identity for credentials that match no configured token or login. Default: first user."""
    rate_limit: RateLimit = Field(default_factory=RateLimit)
    auth: Auth = Field(default_factory=Auth)
    pulls: Pulls = Field(default_factory=Pulls)
    labels: Labels = Field(default_factory=Labels)
    webhook_timeout: float = 10.0
    """Seconds per webhook delivery attempt."""
    users: list[User] = Field(default_factory=lambda: [User(login="admin", site_admin=True)])
    organizations: list[Organization] = Field(default_factory=list)
    repositories: list[Repository] = Field(default_factory=list)
    apps: list[App] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> GhesConfig:
        if not self.users:
            raise ValueError("at least one user is required")
        owners: dict[str, str] = {}
        for kind, login in [("user", u.login) for u in self.users] + [
            ("organization", o.login) for o in self.organizations
        ]:
            key = login.lower()
            if key in owners:
                raise ValueError(f"duplicate login {login!r} ({owners[key]} and {kind})")
            owners[key] = kind
        user_logins = {u.login.lower() for u in self.users}
        if self.default_user and self.default_user.lower() not in user_logins:
            raise ValueError(f"default_user {self.default_user!r} is not a configured user")
        for org in self.organizations:
            for m in org.members or []:
                if m.lower() not in user_logins:
                    raise ValueError(f"organization {org.login}: member {m!r} is not a user")
            for m in org.admins:
                if m.lower() not in user_logins:
                    raise ValueError(f"organization {org.login}: admin {m!r} is not a user")
        for r in self.repositories:
            for m in r.admins:
                if m.lower() not in user_logins:
                    raise ValueError(f"repository {r.owner}/{r.name}: admin {m!r} is not a user")
        hook_ids = [h.id for o in [*self.organizations, *self.repositories] for h in o.hooks
                    if h.id is not None]
        if len(hook_ids) != len(set(hook_ids)):
            raise ValueError("duplicate webhook id")
        seen: set[str] = set()
        for r in self.repositories:
            if r.owner.lower() not in owners:
                raise ValueError(f"repository {r.owner}/{r.name}: unknown owner {r.owner!r}")
            key = f"{r.owner}/{r.name}".lower()
            if key in seen:
                raise ValueError(f"duplicate repository {r.owner}/{r.name}")
            seen.add(key)
        tokens: set[str] = set()
        for u in self.users:
            for t in u.token_objects():
                if t.value in tokens:
                    raise ValueError("a token is configured for more than one user")
                tokens.add(t.value)
        self._check_apps(owners, seen)
        ids: set[int] = set()
        for obj in [*self.users, *self.organizations]:
            if obj.id is not None:
                if obj.id in ids:
                    raise ValueError(f"duplicate id {obj.id}")
                ids.add(obj.id)
        return self


    def _check_apps(self, owners: dict[str, str], repos: set[str]) -> None:
        slug = self.enterprise.slug.lower()
        app_ids: set[int] = set()
        slugs: set[str] = set()
        inst_ids: set[int] = set()
        for app in self.apps:
            if app.id in app_ids or app.slug in slugs:
                raise ValueError(f"duplicate app id or slug ({app.id}, {app.slug})")
            app_ids.add(app.id)
            slugs.add(app.slug)
            owner = app.owner.lower()
            if owner != slug and owners.get(owner) != "organization":
                raise ValueError(
                    f"app {app.slug}: owner {app.owner!r} is neither an organization nor the "
                    f"enterprise {self.enterprise.slug!r}"
                )
            if self.auth.strict and not app.public_key:
                raise ValueError(f"app {app.slug}: auth.strict needs a public_key")
            for inst in app.installations:
                if inst.id in inst_ids:
                    raise ValueError(f"duplicate installation id {inst.id}")
                inst_ids.add(inst.id)
                account = inst.account.lower()
                if account != slug and account not in owners:
                    raise ValueError(f"installation {inst.id}: unknown account {inst.account!r}")
                for name in inst.repositories:
                    full = name if "/" in name else f"{inst.account}/{name}"
                    if full.lower() not in repos:
                        raise ValueError(f"installation {inst.id}: unknown repository {name!r}")
                    if account != slug and not full.lower().startswith(account + "/"):
                        raise ValueError(
                            f"installation {inst.id}: {full} is not owned by {inst.account}"
                        )


def parse_config(raw: Any) -> GhesConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("ghes.yaml must be a mapping")
    return GhesConfig.model_validate(raw)


def load_config(path: Path) -> GhesConfig:
    """Load ``ghes.yaml``; a missing file gives the default config (one ``admin`` user)."""
    if not path.exists():
        return GhesConfig()
    return parse_config(yaml.safe_load(path.read_text()))
