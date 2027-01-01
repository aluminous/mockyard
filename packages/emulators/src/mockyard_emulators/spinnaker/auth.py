"""Opt-in Gate authentication and Fiat-like authorization (``config/spinnaker/auth.yaml``).

Without ``auth.yaml`` nothing here runs: every caller is ``anonymous``, as in the recording
(Fiat was off in the capture). With it, requests entering the Gate app pass :func:`gate_hook`
(the one hook in ``gate.build_gate``), which authenticates them like Gate 1.21.0 and applies
the permission checks Gate, Front50 0.26.2, Orca 2.19.0 and Clouddriver 7.3.3 make, each with
the answer that service chain gives. The executions record the caller (``trigger.user``,
``authentication``), a ``deployManifest`` checks the execution user's WRITE permission on its
account (:func:`account_denial`), a ``manualJudgment`` checks ``requiredJudgmentRoles``
(:func:`judgment_authorized`).

Upstream sources (tags ``gate version-1.21.0``, ``fiat v1.26.0``, ``kork v7.99.1``, ``front50
version-0.26.2``, ``orca version-2.19.0``, ``clouddriver version-7.3.3``) are named where each
rule is applied; docs/FIDELITY.md ("Gate authentication and authorization") lists them. Every
answer body is built in the "Answers" section below; the ones without a source are tagged
``assumed`` there.

Diagnosability: every denial (and every request without valid credentials) is a journal event
``spinnaker.auth.denied`` with entity ``spinnaker/auth/denials/<n>`` naming the user, roles,
the missing permission and the upstream check; answers carry ``x-mockyard-auth`` with the
same one-line reason; ``spinnaker/auth/users/<name>`` shows each caller's roles and
permissions; ``GET /__spinnaker/auth/users/<name>`` answers "who is this and what may they do".
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from mockyard_emulators.core import entity_path
from mockyard_emulators.spinnaker import x509
from mockyard_emulators.spinnaker.model import allowed_accounts_order

if TYPE_CHECKING:
    from mockyard_emulators.spinnaker.app import SpinnakerEmulator
    from mockyard_emulators.spinnaker.model import Execution, Stage

PRINCIPAL_KEY = "mockyard.principal"
"""Where :func:`gate_hook` leaves the authenticated :class:`Principal` in the ASGI scope."""
AUTH_HEADER = "x-mockyard-auth"
"""Mockyard's own header on denials and unauthenticated answers: the reason in one line."""
AUTHORIZATIONS = ("READ", "WRITE", "EXECUTE")
DENIALS_KEPT = 500
X509_SERVICE_PORT = 8085
"""The hub's ``spinnaker`` Service port for the x509 listener (cluster/spinnaker_x509.py)."""

log = logging.getLogger(__name__)


class AuthConfigError(ValueError):
    pass


# ----------------------------------------------------------------------------------- config


@dataclass
class AuthUser:
    name: str
    password: str | None = None
    roles: list[str] = field(default_factory=list)


@dataclass
class ServiceAccount:
    name: str
    member_of: list[str] = field(default_factory=list)


@dataclass
class X509Settings:
    port: int = 8085
    host: str | None = None
    dir: Path = Path("x509")
    role_oid: str | None = None
    required_roles: list[str] = field(default_factory=list)

    @property
    def ca(self) -> Path:
        return self.dir / x509.CA_CERT

    @property
    def cert(self) -> Path:
        return self.dir / x509.SERVER_CERT

    @property
    def key(self) -> Path:
        return self.dir / x509.SERVER_KEY


@dataclass
class AuthConfig:
    """``config/spinnaker/auth.yaml`` (docs/spinnaker.md, "Authentication and authorization")."""

    enabled: bool = False
    basic: bool = False
    x509: X509Settings | None = None
    fiat: bool = True
    users: list[AuthUser] = field(default_factory=list)
    service_accounts: list[ServiceAccount] = field(default_factory=list)
    admin_roles: list[str] = field(default_factory=list)
    accounts: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    allow_access_to_unknown_applications: bool = False

    def user(self, name: str) -> AuthUser | None:
        return next((u for u in self.users if u.name.lower() == name.lower()), None)

    def service_account(self, name: str) -> ServiceAccount | None:
        return next((s for s in self.service_accounts if s.name.lower() == name.lower()), None)

    @classmethod
    def load(cls, path: Path) -> AuthConfig:
        from mockyard_emulators.spinnaker.config import _check_keys, _yaml

        if not path.exists():
            return cls()
        data = _yaml(path)
        where = str(path)
        _check_keys(where, data, {"enabled", "basic", "x509", "fiat", "users",
                                  "service_accounts", "admin_roles", "accounts",
                                  "allow_access_to_unknown_applications"})

        def names(value: Any, what: str) -> list[str]:
            if value is None:
                return []
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise AuthConfigError(f"{where}: {what} must be a list of strings")
            return [str(v) for v in value]

        users = []
        for i, raw in enumerate(data.get("users") or []):
            if not isinstance(raw, dict) or not raw.get("name"):
                raise AuthConfigError(f"{where}: users[{i}] needs a name")
            _check_keys(f"{where}: users[{i}]", raw, {"name", "password", "roles"})
            users.append(AuthUser(str(raw["name"]), None if raw.get("password") is None
                                  else str(raw["password"]),
                                  names(raw.get("roles"), f"users[{i}].roles")))
        sas = []
        for i, raw in enumerate(data.get("service_accounts") or []):
            if not isinstance(raw, dict) or not raw.get("name"):
                raise AuthConfigError(f"{where}: service_accounts[{i}] needs a name")
            _check_keys(f"{where}: service_accounts[{i}]", raw, {"name", "memberOf"})
            sas.append(ServiceAccount(str(raw["name"]),
                                      names(raw.get("memberOf"),
                                            f"service_accounts[{i}].memberOf")))
        accounts: dict[str, dict[str, list[str]]] = {}
        for name, perms in (data.get("accounts") or {}).items():
            if not isinstance(perms, dict):
                raise AuthConfigError(f"{where}: accounts.{name} must map READ/WRITE to roles")
            _check_keys(f"{where}: accounts.{name}", perms, {"READ", "WRITE"})
            accounts[str(name)] = {str(k): names(v, f"accounts.{name}.{k}")
                                   for k, v in perms.items()}
        x509_cfg = None
        raw_x = data.get("x509", False)
        if raw_x is not False:  # `x509:`, `x509: {}` and `x509: true` mean the defaults
            raw_x = {} if raw_x is True or raw_x is None else raw_x
            if not isinstance(raw_x, dict):
                raise AuthConfigError(f"{where}: x509 must be true or a mapping")
            _check_keys(f"{where}: x509", raw_x, {"port", "host", "dir", "role_oid",
                                                  "required_roles"})
            d = Path(str(raw_x.get("dir", "x509"))).expanduser()
            x509_cfg = X509Settings(
                port=int(raw_x.get("port", 8085)), host=raw_x.get("host"),
                dir=d if d.is_absolute() else path.parent / d,
                role_oid=str(raw_x["role_oid"]) if raw_x.get("role_oid") else None,
                required_roles=names(raw_x.get("required_roles"), "x509.required_roles"))
        cfg = cls(enabled=bool(data.get("enabled", True)), basic=bool(data.get("basic", False)),
                  x509=x509_cfg, fiat=bool(data.get("fiat", True)), users=users,
                  service_accounts=sas, admin_roles=names(data.get("admin_roles"), "admin_roles"),
                  accounts=accounts,
                  allow_access_to_unknown_applications=bool(
                      data.get("allow_access_to_unknown_applications", False)))
        if cfg.enabled and not cfg.basic and cfg.x509 is None:
            raise AuthConfigError(f"{where}: enable at least one of basic or x509")
        return cfg


# -------------------------------------------------------------------------------- principals


@dataclass
class Principal:
    """Gate's ``User``: ``name`` (e-mail for x509), the roles the authentication gave (Fiat's
    external roles), how it authenticated, ``allowedAccounts``."""

    name: str
    via: str
    external_roles: list[str] = field(default_factory=list)
    allowed_accounts: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    """Fiat's view (external roles plus the configured ones), lowercase."""


@dataclass
class Identity:
    """What an execution records about its caller (``authentication``)."""

    user: str
    allowed_accounts: list[str]


class AuthState:
    """Per-emulator auth bookkeeping: sessions, Fiat's stored logins, denials, seen users."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.external_roles: dict[str, list[str]] = {}
        """Fiat ``loginWithRoles``: the roles a user's last x509 login brought (used later for
        that user's executions)."""
        self.denials: list[dict[str, Any]] = []
        self.denial_count = 0
        self.generation = -1
        self.seen: dict[str, str] = {}
        self.listener: x509.X509Listener | None = None
        self.listener_key: tuple[Any, ...] | None = None
        """What the running listener was started from (port, host, certificate files)."""
        self.listener_error: str | None = None
        self.managed = False
        """The process owner started the listener: config reloads start, stop or rebind it."""


def state(emu: SpinnakerEmulator) -> AuthState:
    st = getattr(emu, "_auth_state", None)
    if st is None:
        st = AuthState()
        emu._auth_state = st  # type: ignore[attr-defined]
    return st


def config(emu: SpinnakerEmulator) -> AuthConfig:
    return getattr(emu.config, "auth", None) or AuthConfig()


def enabled(emu: SpinnakerEmulator) -> bool:
    return config(emu).enabled


# -------------------------------------------------------------------------------------- Fiat


def _lower(names: list[str] | tuple[str, ...]) -> list[str]:
    return list(dict.fromkeys(n.strip().lower() for n in names if n and n.strip()))


class Fiat:
    """The permission model of ``fiat-api``'s ``FiatPermissionEvaluator`` over the emulator's
    applications (Front50 ``permissions`` attribute), accounts (``auth.yaml accounts``) and
    service accounts (``memberOf``)."""

    def __init__(self, emu: SpinnakerEmulator) -> None:
        self.emu = emu
        self.cfg = config(emu)

    # -- roles

    def roles(self, name: str, external: list[str] | None = None) -> list[str]:
        """Fiat role names (lowercase, ``Role.setName``): a service account's ``memberOf``
        (``ServiceAccount.toUserPermission``), else the login's external roles merged with
        the role provider's (here: ``users[].roles``)."""
        sa = self.cfg.service_account(name)
        if sa is not None:
            return _lower(sa.member_of)
        if external is None:
            external = state(self.emu).external_roles.get(name.lower(), [])
        user = self.cfg.user(name)
        return _lower([*external, *(user.roles if user else [])])

    def is_admin(self, roles: list[str]) -> bool:
        return bool(set(roles) & set(_lower(self.cfg.admin_roles)))

    # -- resources

    def applications(self) -> dict[str, Mapping[str, Any]]:
        """Front50 applications plus Clouddriver's (seen in deployed monikers), by lower name
        (``DefaultApplicationResourceProvider.loadAll``)."""
        out: dict[str, Mapping[str, Any]] = {}
        for name, attrs in self.emu.store.applications.items():
            out.setdefault(name.lower(), attrs)
        for rec in self.emu.store.applied_records():
            ex = self.emu.store.executions.get(rec.execution_id or "")
            if ex is not None:
                out.setdefault(ex.application.lower(), {"name": ex.application})
        return out

    def app_permissions(self, app: str) -> dict[str, list[str]] | None:
        """Resolved permissions of a known application: ``None`` = unrestricted (no roles
        anywhere: ``Permissions.isRestricted``); EXECUTE falls back to READ's roles when not
        given (``fiat.executeFallback: READ``, ``FiatServerConfigurationProperties``)."""
        attrs = self.applications().get(app.lower()) or {}
        raw = attrs.get("permissions") if isinstance(attrs, Mapping) else None
        if not isinstance(raw, Mapping):
            return None
        perms = {a: _lower([str(r) for r in raw.get(a) or []]) for a in AUTHORIZATIONS}
        if not any(perms.values()):
            return None
        if "EXECUTE" not in raw:
            perms["EXECUTE"] = list(perms["READ"])
        return perms

    def account_permissions(self, account: str) -> dict[str, list[str]] | None:
        raw = self.cfg.accounts.get(account)
        if raw is None:
            return None
        perms = {a: _lower(raw.get(a) or []) for a in ("READ", "WRITE")}
        return perms if any(perms.values()) else None

    # -- checks (``permissionContains``)

    def check(self, name: str, roles: list[str], rtype: str, resource: str,
              authz: str = "") -> str | None:
        """``None`` when permitted, else why not (one line)."""
        if not self.cfg.fiat:
            return None
        if self.is_admin(roles):
            return None
        if rtype == "APPLICATION":
            if resource.lower() not in self.applications():
                if self.cfg.allow_access_to_unknown_applications:
                    return None
                return (f"application {resource} is not known to Front50/Clouddriver (Fiat "
                        "grants nothing on unknown applications; "
                        "allow_access_to_unknown_applications is false)")
            perms = self.app_permissions(resource)
            if perms is None or set(perms.get(authz) or []) & set(roles):
                return None
            return (f"{authz} on application {resource} needs one of the roles "
                    f"{perms.get(authz) or []}; {name} has {roles}")
        if rtype == "ACCOUNT":
            if self.emu.config.accounts.kube(resource) is None:
                return f"account {resource} is not configured"
            perms = self.account_permissions(resource)
            if perms is None or set(perms.get(authz) or []) & set(roles):
                return None
            return (f"{authz} on account {resource} needs one of the roles "
                    f"{perms.get(authz) or []}; {name} has {roles}")
        if rtype == "SERVICE_ACCOUNT":
            sa = self.cfg.service_account(resource)
            if sa is None:
                return f"service account {resource} does not exist"
            member_of = _lower(sa.member_of)
            # BaseServiceAccountResourceProvider: memberOf non-empty and (AND mode) every
            # memberOf role held by the user
            if member_of and set(member_of) <= set(roles):
                return None
            return (f"service account {resource} (memberOf {member_of}) needs all of those "
                    f"roles; {name} has {roles}")
        return f"unknown resource type {rtype}"

    def allowed_accounts(self, name: str, roles: list[str]) -> list[str]:
        """``AllowedAccountsSupport.filterAllowedAccounts``: accounts with WRITE (every account
        without Fiat: no account restrictions configured)."""
        return allowed_accounts_order(
            a.name for a in self.emu.config.accounts.kubernetes
            if self.check(name, roles, "ACCOUNT", a.name, "WRITE") is None)

    def service_accounts_of(self, name: str, roles: list[str]) -> list[str]:
        if not self.cfg.fiat:
            return []
        return [sa.name for sa in self.cfg.service_accounts
                if self.check(name, roles, "SERVICE_ACCOUNT", sa.name) is None]

    def view(self, name: str, external: list[str] | None = None) -> dict[str, Any]:
        """Who ``name`` is to Fiat and what they may do (admin API, user entities)."""
        roles = self.roles(name, external)
        sa = self.cfg.service_account(name)
        apps = {}
        for app in sorted(self.applications()):
            apps[app] = [a for a in AUTHORIZATIONS
                         if self.check(name, roles, "APPLICATION", app, a) is None]
        accounts = {a.name: [p for p in ("READ", "WRITE")
                             if self.check(name, roles, "ACCOUNT", a.name, p) is None]
                    for a in self.emu.config.accounts.kubernetes}
        return {"name": name, "kind": "serviceAccount" if sa else "user",
                "fiat": self.cfg.fiat, "admin": self.is_admin(roles), "roles": roles,
                "allowedAccounts": self.allowed_accounts(name, roles),
                "applications": apps, "accounts": accounts,
                "serviceAccounts": self.service_accounts_of(name, roles),
                "unknownApplications": "allowed" if
                self.cfg.allow_access_to_unknown_applications else "denied"}


# --------------------------------------------------------------------------------- answers
#
# Every body an auth decision answers with. ``gate_error`` is Gate's error shape (kork
# ``GenericErrorController``: DefaultErrorAttributes without ``path``).


def _gate_error(status: int, message: str, **kw: Any) -> Response:
    from mockyard_emulators.spinnaker.gate import gate_error

    return gate_error(status, message, **kw)


def _with_reason(response: Response, reason: str) -> Response:
    response.headers[AUTH_HEADER] = reason.replace("\n", " ")[:900]
    return response


def answer_login_redirect(scope: Scope, reason: str) -> Response:
    """No (or bad) credentials with ``basic``: ``302`` to ``<host>/login``, empty body, for
    every method and Accept header: gate-basic ``BasicAuthConfig`` sets
    ``LoginUrlAuthenticationEntryPoint("/login")`` as the httpBasic entry point next to
    ``formLogin`` (whose entry point is the same login URL), so neither the XHR-401 default
    of ``HttpBasicConfigurer`` nor a method-dependent answer applies."""
    resp = Response(b"", status_code=302, media_type=None,
                    headers={"location": _absolute(scope, "/login")})
    return _with_reason(resp, reason)


def answer_x509_only_forbidden(reason: str) -> Response:
    """x509 alone, a request on the main port (no certificate) or a certificate rejected by
    ``x509.required-roles``: Spring's default ``Http403ForbiddenEntryPoint``
    (``sendError(403, "Access Denied")``) rendered by kork's error controller."""
    return _with_reason(_gate_error(403, "Access Denied"), reason)


def answer_gate_denied(reason: str) -> Response:
    """Gate's own ``@PreAuthorize`` failing: kork ``GenericExceptionHandlers
    .handleAccessDeniedException`` -> ``403`` ``Access is denied``."""
    return _with_reason(_gate_error(403, "Access is denied"), reason)


def answer_relayed_403(url: str, reason: str, *, iso: bool) -> Response:
    """A downstream ``403`` (Front50/Orca ``@PreAuthorize``/``@PostAuthorize``) relayed by
    Gate's ``handleRetrofitError``: ``message: "403 "``, the downstream JSON as ``body``,
    ``url`` (the shape of the recorded relayed 404s, gate-api/27, 61). Downstream body
    ``{timestamp, status: 403, error: Forbidden, message: Access is denied}``; the URLs'
    query strings are assumed."""
    from mockyard_emulators.spinnaker.gate import _iso_now
    from mockyard_emulators.spinnaker.model import now_ms

    inner = {"timestamp": _iso_now() if iso else now_ms(), "status": 403,
             "error": "Forbidden", "message": "Access is denied"}
    return _with_reason(_gate_error(403, "403 ", body=json.dumps(inner, separators=(",", ":")),
                                    url=url), reason)


def answer_trigger_denied(reason: str) -> Response:
    """``POST /pipelines/{app}/{id}`` without READ: Front50's 403 for the config lookup
    becomes Gate's ``PipelineExecutionException(e.message)`` (an ``InvalidRequestException``):
    ``400`` ``"403 "``, like the recorded plan failure ``"400 "`` (gate-api/66)."""
    return _with_reason(_gate_error(400, "403 "), reason)


def answer_save_denied(reason: str) -> Response:
    """``POST /pipelines`` denied by Front50 (WRITE or ``hasRunAsUserPermission``): Orca's
    ``savePipeline`` task ends TERMINAL with ``errors: ["Access is denied"]`` and Gate throws
    ``PipelineException(errors[0])``: ``400`` ``Access is denied``."""
    return _with_reason(_gate_error(400, "Access is denied"), reason)


def answer_empty_200(reason: str) -> Response:
    """``GET /pipelines/{id}`` (and ``evaluateExpression``) without READ: Orca's
    ``@PostAuthorize`` 403 is a ``RetrofitError`` that Gate's controller swallows unless it is
    a 404, so the method returns null: ``200`` with an empty body."""
    return _with_reason(Response(b"", status_code=200, media_type=None), reason)


def user_json(p: Principal, fiat_roles: list[str]) -> dict[str, Any]:
    """``GET /auth/user``: kork ``User`` serialised by Gate's plain ObjectMapper (fields in
    declaration order, then the getter-only properties: features/auth/anonymous/01);
    ``roles`` = Fiat's roles when it has any (``AuthController.user``), ``authorities`` the
    same names."""
    roles = sorted(fiat_roles) if fiat_roles else list(p.external_roles or ["USER"])
    return {"email": p.name, "username": p.name, "firstName": None, "lastName": None,
            "roles": roles, "allowedAccounts": list(p.allowed_accounts),
            "enabled": True, "accountNonExpired": True, "credentialsNonExpired": True,
            "accountNonLocked": True, "authorities": [{"authority": r} for r in roles]}


LOGIN_PAGE = ("<!DOCTYPE html><html><head><title>Please sign in</title></head><body>"
              "<form method=\"post\" action=\"/login\"><h2>Please sign in</h2>"
              "<input name=\"username\" placeholder=\"Username\"> "
              "<input name=\"password\" type=\"password\" placeholder=\"Password\"> "
              "<button type=\"submit\">Sign in</button></form></body></html>")
"""Spring's ``DefaultLoginPageGeneratingFilter`` page, reduced (assumed markup)."""
LOGGED_OUT = "Logged out."
"""``/auth/loggedOut`` (Gate picks one of a list of film quotes; assumed text)."""


def _absolute(scope: Scope, path: str) -> str:
    host = dict(scope.get("headers") or []).get(b"host", b"").decode() or "localhost"
    return f"{scope.get('scheme', 'http')}://{host}{path}"


# ------------------------------------------------------------------------- authentication


def _headers(scope: Scope) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in scope.get("headers") or []:
        out.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
    return out


def _cookie(headers: Mapping[str, str], name: str) -> str | None:
    for part in headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


def _basic_credentials(headers: Mapping[str, str]) -> tuple[str, str] | None | bool:
    """``(user, password)``, ``None`` without the header, ``False`` when malformed."""
    value = headers.get("authorization", "")
    if not value.lower().startswith("basic "):
        return None
    try:
        user, sep, password = base64.b64decode(value[6:].strip()).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return (user, password) if sep else False


def _principal(emu: SpinnakerEmulator, name: str, via: str, external: list[str]) -> Principal:
    fiat = Fiat(emu)
    roles = fiat.roles(name, external)
    return Principal(name=name, via=via, external_roles=external,
                     allowed_accounts=fiat.allowed_accounts(name, roles), roles=roles)


PERMIT_ALL = [(None, re.compile(p)) for p in (r"^/auth/user$", r"^/auth/loggedOut$",
                                              r"^/health$", r".*/favicon\.ico$",
                                              r"^/plugins/deck/.*", r"^/login$",
                                              r"^/auth/logout$")] + [
    ("POST", re.compile(p)) for p in (r"^/webhooks/.*", r"^/notifications/callbacks/.*",
                                      r"^/managed/notifications/callbacks/.*")]
"""gate-core ``AuthConfig.configure``: ``permitAll`` paths (OPTIONS too); everything else
``authenticated()``."""


def _permitted_anonymously(method: str, path: str) -> bool:
    if method == "OPTIONS":
        return True
    return any((m is None or m == method) and rx.match(path) for m, rx in PERMIT_ALL)


# -------------------------------------------------------------------------- authorization


@dataclass
class Rule:
    method: str
    pattern: re.Pattern[str]
    resource: str
    """``app`` (path), ``execution`` (path id), ``body`` (pipeline save)."""
    authz: str
    answer: Callable[[re.Match[str], str], Response]
    upstream: str


ORCA = "http://spin-orca.spinnaker.svc.cluster.local:8083"
FRONT50 = "http://spin-front50.spinnaker.svc.cluster.local:8080"

RULES = [
    Rule("GET", re.compile(r"^/applications/(?P<app>[^/]+)$"), "app", "READ",
         lambda m, r: answer_relayed_403(f"{FRONT50}/v2/applications/{m['app']}", r, iso=True),
         "Front50 ApplicationsController.get @PostAuthorize READ"),
    Rule("GET", re.compile(r"^/applications/(?P<app>[^/]+)/pipelineConfigs(/.*)?$"), "app",
         "READ",
         lambda m, r: answer_relayed_403(f"{FRONT50}/pipelines/{m['app']}?refresh=true", r,
                                         iso=True),
         "Front50 PipelineController.listByApplication @PreAuthorize READ"),
    Rule("GET", re.compile(r"^/applications/(?P<app>[^/]+)/pipelines$"), "app", "READ",
         lambda m, r: answer_relayed_403(f"{ORCA}/applications/{m['app']}/pipelines", r,
                                         iso=False),
         "Orca TaskController.getApplicationPipelines @PreAuthorize READ"),
    Rule("POST", re.compile(r"^/pipelines/v2/(?P<app>[^/]+)/.+$"), "app", "EXECUTE",
         lambda m, r: answer_gate_denied(r),
         "Gate PipelineController.invokePipelineConfigViaEcho @PreAuthorize EXECUTE"),
    Rule("POST", re.compile(r"^/pipelines/(?P<app>[^/]+)/(?P<name>.+)$"), "app", "READ",
         lambda m, r: answer_trigger_denied(r),
         "Front50 PipelineController.listByApplication @PreAuthorize READ (Gate's config "
         "lookup; Gate 1.21.0 checks no EXECUTE on this endpoint)"),
    Rule("DELETE", re.compile(r"^/pipelines/(?P<app>[^/]+)/(?P<name>.+)$"), "app", "WRITE",
         lambda m, r: answer_relayed_403(f"{FRONT50}/pipelines/{m['app']}/{m['name']}", r,
                                         iso=True),
         "Front50 PipelineController.delete @PreAuthorize WRITE"),
    Rule("GET", re.compile(r"^/pipelines/(?P<id>[^/]+)$"), "execution", "READ",
         lambda m, r: answer_empty_200(r), "Orca TaskController.getPipeline @PostAuthorize READ"),
    Rule("GET", re.compile(r"^/pipelines/(?P<id>[^/]+)/evaluateExpression$"), "execution",
         "READ", lambda m, r: answer_empty_200(r),
         "Orca TaskController.evaluateExpressionForExecution @PreAuthorize READ"),
    Rule("PUT", re.compile(r"^/pipelines/(?P<id>[^/]+)/cancel$"), "execution", "EXECUTE",
         lambda m, r: answer_relayed_403(f"{ORCA}/pipelines/{m['id']}/cancel?force=false", r,
                                         iso=False),
         "Orca TaskController.cancel @PreAuthorize EXECUTE"),
    Rule("PATCH", re.compile(r"^/pipelines/(?P<id>[^/]+)/stages/(?P<stage>[^/]+)$"),
         "execution", "EXECUTE",
         lambda m, r: answer_relayed_403(f"{ORCA}/pipelines/{m['id']}/stages/{m['stage']}", r,
                                         iso=False),
         "Orca TaskController.updatePipelineStage @PreAuthorize EXECUTE"),
    Rule("POST", re.compile(r"^/pipelines$"), "body", "WRITE",
         lambda m, r: answer_save_denied(r),
         "Front50 PipelineController.save @PreAuthorize WRITE and "
         "AuthorizationSupport.hasRunAsUserPermission"),
]


def _match(method: str, path: str) -> tuple[Rule, re.Match[str]] | None:
    """The first rule for the request (``/pipelines/v2/...`` is listed before the direct
    trigger)."""
    for rule in RULES:
        m = rule.pattern.match(path) if rule.method == method else None
        if m is not None:
            return rule, m
    return None


def _save_denial(emu: SpinnakerEmulator, p: Principal, body: Any) -> str | None:
    """Front50 ``save``: WRITE on the application, then for every trigger ``runAsUser``: the
    user may use the service account and the service account may EXECUTE the application."""
    if not isinstance(body, Mapping) or not body.get("application"):
        return None
    fiat = Fiat(emu)
    app = str(body["application"])
    why = fiat.check(p.name, p.roles, "APPLICATION", app, "WRITE")
    if why:
        return why
    for trig in body.get("triggers") or []:
        run_as = trig.get("runAsUser") if isinstance(trig, Mapping) else None
        if not run_as:
            continue
        why = fiat.check(p.name, p.roles, "SERVICE_ACCOUNT", str(run_as))
        if why:
            return f"runAsUser {run_as}: {p.name} may not use it ({why})"
        sa_roles = fiat.roles(str(run_as))
        why = fiat.check(str(run_as), sa_roles, "APPLICATION", app, "EXECUTE")
        if why:
            return f"runAsUser {run_as} may not EXECUTE application {app} ({why})"
    return None


# ------------------------------------------------------------------------------ recording


def record_denial(emu: SpinnakerEmulator, *, user: str, via: str, roles: list[str],
                  method: str, path: str, required: str, reason: str, status: int | str,
                  upstream: str, execution: str | None = None) -> dict[str, Any]:
    st = state(emu)
    if st.generation != emu.store.generation:
        st.generation = emu.store.generation
        st.denials.clear()
    st.denial_count += 1
    n = st.denial_count
    rec = {"n": n, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "user": user, "via": via, "roles": roles, "request": f"{method} {path}",
           "required": required, "reason": reason, "answer": status, "upstream": upstream}
    if execution:
        rec["execution"] = execution
    st.denials.append(rec)
    del st.denials[:-DENIALS_KEPT]
    emu.sink.emit("spinnaker.auth.denied", rec,
                  entity=entity_path("spinnaker", "auth", "denials", n), state=rec,
                  correlation=execution)
    return rec


def _seen(emu: SpinnakerEmulator, p: Principal) -> None:
    """``spinnaker/auth/users/<name>``: who called, roles, what they may do (on change)."""
    view = Fiat(emu).view(p.name, p.external_roles)
    view["authenticatedBy"] = p.via
    key = json.dumps(view, sort_keys=True)
    st = state(emu)
    if st.seen.get(p.name) == key:
        return
    st.seen[p.name] = key
    emu.sink.emit("spinnaker.auth.user", {"user": p.name, "via": p.via, "roles": p.roles},
                  entity=entity_path("spinnaker", "auth", "users", p.name), state=view)


# ------------------------------------------------------------------------------ the hook


def principal_of(scope: Mapping[str, Any]) -> Principal | None:
    return scope.get(PRINCIPAL_KEY)


def identity_of(scope: Mapping[str, Any]) -> Identity | None:
    """The caller as executions record it; ``None`` with auth off (anonymous, recorded)."""
    p = principal_of(scope)
    if p is None:
        return None
    return Identity(p.name, list(p.allowed_accounts))


def user_name(scope: Mapping[str, Any]) -> str:
    p = principal_of(scope)
    return p.name if p is not None else "anonymous"


def readable_applications(emu: SpinnakerEmulator, scope: Mapping[str, Any],
                          apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``GET /applications``: Gate ``ApplicationController.getAllApplications``
    ``@PostFilter`` READ (unchanged with auth or Fiat off)."""
    p = principal_of(scope)
    if p is None or not config(emu).fiat:
        return apps
    fiat = Fiat(emu)
    return [a for a in apps
            if fiat.check(p.name, p.roles, "APPLICATION", str(a.get("name")), "READ") is None]


async def _read_body(receive: Receive) -> tuple[bytes, Receive]:
    chunks = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    body = b"".join(chunks)
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return body, replay


async def gate_hook(emu: SpinnakerEmulator, scope: Scope, receive: Receive, send: Send
                    ) -> tuple[Scope, Receive] | None:
    """Authenticate and authorize one Gate request. Returns the scope (carrying the
    :class:`Principal`) and receive channel to continue with, or ``None`` when it answered."""
    cfg = config(emu)
    method, path = scope.get("method", "GET"), scope.get("path", "")

    async def respond(resp: Response) -> None:
        await resp(scope, receive, send)

    if not cfg.enabled:
        return scope, receive
    headers = _headers(scope)
    peer = scope.get(x509.TLS_SCOPE_KEY)
    principal: Principal | None = None
    reason = ""
    if peer is not None and cfg.x509 is not None:
        # gate-x509: the API port's chain (x509 is the catch-all there)
        name = x509.identity(peer.get("cert") or {})
        if name:
            external = [name]
            if cfg.x509.role_oid:
                external += x509.extension_roles(peer.get("der"), cfg.x509.role_oid)
            state(emu).external_roles[name.lower()] = _lower(external)
            principal = _principal(emu, name, "x509", external)
            required = _lower(cfg.x509.required_roles)
            if required and not set(required) & set(principal.roles):
                reason = (f"x509 user {name} with roles {principal.roles} has none of the "
                          f"required roles {required} (x509.required_roles)")
                principal = None
        else:
            reason = "the client certificate has neither an e-mail SAN nor a subject CN"
        if principal is None and not _permitted_anonymously(method, path):
            record_denial(emu, user="?", via="x509", roles=[], method=method, path=path,
                          required="authentication", reason=reason, status=403,
                          upstream="Http403ForbiddenEntryPoint (gate-x509)")
            await respond(answer_x509_only_forbidden(reason))
            return None
    elif cfg.basic:
        if path == "/login":
            await respond(await _login(emu, scope, receive, method))
            return None
        if path == "/auth/logout":
            sid = _cookie(headers, "SESSION")
            if sid:
                state(emu).sessions.pop(sid, None)
            await respond(Response(b"", status_code=302, media_type=None,
                                   headers={"location": _absolute(scope, "/auth/loggedOut")}))
            return None
        creds = _basic_credentials(headers)
        if creds:
            user = cfg.user(creds[0])
            if user is not None and user.password is not None and user.password == creds[1]:
                principal = _principal(emu, user.name, "basic", [])
            else:
                reason = f"bad Basic credentials for {creds[0]!r}"
        elif creds is False:
            reason = "malformed Authorization: Basic header"
        else:
            sid = _cookie(headers, "SESSION")
            name = state(emu).sessions.get(sid or "")
            if name:
                principal = _principal(emu, name, "session", [])
            else:
                reason = ("no credentials (send Authorization: Basic, or log in with POST "
                          "/login and send the SESSION cookie)")
        if principal is None and (reason.startswith("bad") or reason.startswith("malformed")
                                  or not _permitted_anonymously(method, path)):
            record_denial(emu, user=creds[0] if creds else "?", via="basic", roles=[],
                          method=method, path=path, required="authentication", reason=reason,
                          status=302, upstream="LoginUrlAuthenticationEntryPoint (gate-basic)")
            await respond(answer_login_redirect(scope, reason))
            return None
    elif not _permitted_anonymously(method, path):
        reason = ("x509 is the only authentication: call the API port "
                  f"({x509_url(emu) or 'not listening'}) with a client certificate")
        record_denial(emu, user="?", via="none", roles=[], method=method, path=path,
                      required="authentication", reason=reason, status=403,
                      upstream="Http403ForbiddenEntryPoint (gate-x509)")
        await respond(answer_x509_only_forbidden(reason))
        return None

    if principal is not None:
        _seen(emu, principal)
    if path == "/auth/user" and method == "GET":
        await respond(_auth_user(emu, principal))
        return None
    if path == "/auth/user/serviceAccounts" and method == "GET" and principal is not None:
        await respond(_service_accounts(emu, principal, scope))
        return None
    if path == "/auth/loggedOut":
        await respond(Response(LOGGED_OUT, media_type="text/plain;charset=UTF-8"))
        return None

    scope = dict(scope)
    scope[PRINCIPAL_KEY] = principal
    if principal is None or not cfg.fiat:
        return scope, receive
    found = _match(method, path)
    if found is None:
        return scope, receive
    rule, m = found
    why: str | None
    execution_id = None
    if rule.resource == "body":
        raw, receive = await _read_body(receive)
        try:
            body = json.loads(raw) if raw.strip() else None
        except ValueError:
            body = None
        why = _save_denial(emu, principal, body)
        app = str(body.get("application")) if isinstance(body, Mapping) else "?"
    elif rule.resource == "execution":
        ex = emu.store.executions.get(m["id"])
        if ex is None:
            return scope, receive  # the handler's 404
        execution_id, app = ex.id, ex.application
        why = Fiat(emu).check(principal.name, principal.roles, "APPLICATION", app, rule.authz)
    else:
        app = m["app"]
        if rule.upstream.startswith("Front50 ApplicationsController") and \
                app.lower() not in Fiat(emu).applications():
            return scope, receive  # Front50's 404 comes before its @PostAuthorize
        why = Fiat(emu).check(principal.name, principal.roles, "APPLICATION", app, rule.authz)
    if why is None:
        return scope, receive
    resp = rule.answer(m, f"denied: {why} [{rule.upstream}]")
    if rule.resource == "body":
        await emu.config.timing.sleep(emu.config.timing.save_pipeline)
    record_denial(emu, user=principal.name, via=principal.via, roles=principal.roles,
                  method=method, path=path, required=f"{rule.authz} on application {app}",
                  reason=why, status=resp.status_code, upstream=rule.upstream,
                  execution=execution_id)
    await respond(resp)
    return None


async def _login(emu: SpinnakerEmulator, scope: Scope, receive: Receive, method: str
                 ) -> Response:
    """Spring ``formLogin``: ``GET /login`` the page; ``POST /login`` (form ``username``,
    ``password``) -> ``302 /`` with ``Set-Cookie: SESSION=...`` (spring-session cookie,
    ``SameSite`` unset by ``BasicAuthConfig``), failure ``302 /login?error``."""
    if method != "POST":
        return Response(LOGIN_PAGE, media_type="text/html;charset=UTF-8")
    raw, _ = await _read_body(receive)
    form = {k: v[0] for k, v in parse_qs(raw.decode(errors="replace")).items()}
    cfg = config(emu)
    user = cfg.user(form.get("username", ""))
    if user is None or user.password is None or user.password != form.get("password"):
        name = form.get("username", "?")
        reason = f"form login failed for {name!r}"
        record_denial(emu, user=name, via="form", roles=[], method="POST", path="/login",
                      required="authentication", reason=reason, status=302,
                      upstream="UsernamePasswordAuthenticationFilter (gate-basic)")
        return _with_reason(Response(b"", status_code=302, media_type=None, headers={
            "location": _absolute(scope, "/login?error")}), reason)
    sid = base64.b64encode(str(uuid.uuid4()).encode()).decode()
    state(emu).sessions[sid] = user.name
    resp = Response(b"", status_code=302, media_type=None,
                    headers={"location": _absolute(scope, "/")})
    resp.headers["set-cookie"] = f"SESSION={sid}; Path=/; HttpOnly"
    return resp


def _auth_user(emu: SpinnakerEmulator, p: Principal | None) -> Response:
    """``GET /auth/user`` (``permitAll``): the user, or ``200`` with an empty body (the
    controller returns null) when not authenticated."""
    from mockyard_emulators.spinnaker.gate import empty, json_response

    if p is None:
        return empty(200)
    fiat_roles = p.roles if config(emu).fiat else []
    return json_response(user_json(p, fiat_roles))


def _service_accounts(emu: SpinnakerEmulator, p: Principal, scope: Scope) -> Response:
    """``GET /auth/user/serviceAccounts[?application=]`` (``PermissionService``): names of the
    service accounts the user may use; with ``application``, those that may also EXECUTE it
    (assumed filter)."""
    from mockyard_emulators.spinnaker.gate import json_response

    fiat = Fiat(emu)
    names = fiat.service_accounts_of(p.name, p.roles)
    app = parse_qs(scope.get("query_string", b"").decode()).get("application", [""])[0].strip()
    if app:
        names = [n for n in names
                 if fiat.check(n, fiat.roles(n), "APPLICATION", app, "EXECUTE") is None]
    return json_response(names)


# ---------------------------------------------------------------------- inside executions


def execution_identity(emu: SpinnakerEmulator, execution: Execution) -> tuple[str, list[str]]:
    user = getattr(execution, "user", "anonymous") or "anonymous"
    return user, Fiat(emu).roles(user)


def account_denial(emu: SpinnakerEmulator, execution: Execution, stage: Stage,
                   account: str) -> str | None:
    """Clouddriver ``DescriptionAuthorizerService.authorize``: the operation's account needs
    WRITE for the execution's user (Orca sends ``authentication.user``); the message is
    ``Access denied to account <name>`` (``Validation Failed``, 400)."""
    cfg = config(emu)
    if not cfg.enabled or not cfg.fiat:
        return None
    user, roles = execution_identity(emu, execution)
    why = Fiat(emu).check(user, roles, "ACCOUNT", account, "WRITE")
    if why is None:
        return None
    record_denial(emu, user=user, via="execution", roles=roles, method="deployManifest",
                  path=f"{execution.id}/{stage.name}", required=f"WRITE on account {account}",
                  reason=why, status="stage TERMINAL",
                  upstream="Clouddriver DescriptionAuthorizerService (account WRITE)",
                  execution=execution.id)
    return f"Access denied to account {account}"


def judgment_authorized(emu: SpinnakerEmulator, execution: Execution, stage: Stage,
                        context: Mapping[str, Any]) -> bool:
    """Orca ``ManualJudgmentStage``/``ManualJudgmentAuthorization``: with
    ``requiredJudgmentRoles`` (else ``selectedStageRoles``) the judging user
    (``lastModified.user``) needs one of them, or admin; otherwise the stage stays RUNNING with
    ``judgmentStatus`` reset to ``""``."""
    cfg = config(emu)
    if not cfg.enabled or not cfg.fiat:
        return True
    required = _lower([str(r) for r in (context.get("requiredJudgmentRoles")
                                        or context.get("selectedStageRoles") or [])])
    if not required:
        return True
    user = str((stage.last_modified or {}).get("user") or "")
    if not user:
        return False
    fiat = Fiat(emu)
    roles = fiat.roles(user)
    if fiat.is_admin(roles) or set(required) & set(roles):
        return True
    record_denial(emu, user=user, via="judgment", roles=roles,
                  method="manualJudgment", path=f"{execution.id}/{stage.name}",
                  required=f"one of the judgment roles {required}",
                  reason=f"{user} has {roles}", status="judgment ignored (stage RUNNING)",
                  upstream="Orca ManualJudgmentAuthorization.isAuthorized",
                  execution=execution.id)
    return False


def run_as_identity(emu: SpinnakerEmulator, trigger: Mapping[str, Any]) -> Identity | None:
    """An automated trigger's execution user: its ``runAsUser`` (Echo/Orca run it as that
    service account), with the service account's allowed accounts; ``None`` without one or
    with auth off. For callers that start executions from triggers."""
    run_as = trigger.get("runAsUser")
    if not enabled(emu) or not run_as:
        return None
    fiat = Fiat(emu)
    return Identity(str(run_as), fiat.allowed_accounts(str(run_as), fiat.roles(str(run_as))))


# --------------------------------------------------------------------- admin and listener


def x509_url(emu: SpinnakerEmulator) -> str | None:
    lst = state(emu).listener
    return lst.url if lst is not None and lst._task is not None else None


def x509_warnings(emu: SpinnakerEmulator) -> list[str]:
    """Where the x509 port is advertised (or configured) but nothing listens on it."""
    cfg, st = config(emu), state(emu)
    if st.listener_error:
        return [f"x509: not listening: {st.listener_error}"]
    if not st.managed or x509_url(emu) is not None:
        return []
    if cfg.enabled and cfg.x509 is not None:
        return ["x509: enabled in auth.yaml but not listening"]
    if os.environ.get(x509.HOST_ENV):  # the hub: the `spinnaker` Service advertises 8085
        why = ("auth.yaml does not enable x509" if cfg.enabled else
               "no config/spinnaker/auth.yaml (or enabled: false)")
        return [f"x509: the spinnaker Service advertises port {X509_SERVICE_PORT} but nothing "
                f"listens there: {why} (add `x509: {{}}` to auth.yaml)"]
    return []


def admin_answer(emu: SpinnakerEmulator, path: str) -> Response:
    """``GET /__spinnaker/auth`` (summary), ``/__spinnaker/auth/users/<name>`` (who is this
    and what may they do), ``/__spinnaker/auth/denials`` (the recent denials)."""
    from starlette.responses import JSONResponse

    cfg = config(emu)
    rest = path[len("/__spinnaker/auth"):].strip("/")
    if rest == "":
        return JSONResponse({
            "enabled": cfg.enabled, "basic": cfg.basic, "fiat": cfg.fiat,
            "x509": None if cfg.x509 is None else {
                "url": x509_url(emu), "listening": x509_url(emu) is not None,
                "port": cfg.x509.port, "ca": str(cfg.x509.ca),
                "role_oid": cfg.x509.role_oid, "required_roles": cfg.x509.required_roles,
                "error": state(emu).listener_error},
            "warnings": x509_warnings(emu),
            "users": [{"name": u.name, "basic": u.password is not None, "roles": u.roles}
                      for u in cfg.users],
            "service_accounts": [{"name": s.name, "memberOf": s.member_of}
                                 for s in cfg.service_accounts],
            "admin_roles": cfg.admin_roles, "accounts": cfg.accounts,
            "denials": len(state(emu).denials)})
    if rest == "denials":
        st = state(emu)
        if st.generation != emu.store.generation:
            st.denials.clear()
            st.generation = emu.store.generation
        return JSONResponse({"denials": copy.deepcopy(st.denials)})
    if rest.startswith("users/"):
        from urllib.parse import unquote

        name = unquote(rest[len("users/"):])
        return JSONResponse(Fiat(emu).view(name))
    return JSONResponse({"error": f"no such auth admin path: {path}"}, status_code=404)


def _listener_key(cfg: AuthConfig) -> tuple[Any, ...] | None:
    if not cfg.enabled or cfg.x509 is None:
        return None
    s = cfg.x509
    files = tuple(hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else None
                  for f in (s.ca, s.cert, s.key))
    return (s.port, s.host, str(s.dir), files)


async def start_listener(emu: SpinnakerEmulator) -> str | None:
    """The x509 API port, when ``auth.yaml`` enables it (serve, standalone, tests). The
    caller owns the listener from now on: config reloads follow ``auth.yaml``
    (:func:`sync_listener`)."""
    cfg = config(emu)
    st = state(emu)
    st.managed = True
    if not cfg.enabled or cfg.x509 is None:
        return None
    if st.listener is not None:
        return st.listener.url
    s = cfg.x509
    def handshake_failed(reason: str) -> None:
        log.warning("x509 port: %s", reason)
        record_denial(emu, user="?", via="x509", roles=[], method="TLS", path="handshake",
                      required="a client certificate signed by the test CA", reason=reason,
                      status="TLS handshake failure (no HTTP answer)",
                      upstream="Tomcat connector clientAuth NEED (kork-tomcat)")

    st.listener = x509.X509Listener(emu, ca=s.ca, cert=s.cert, key=s.key, port=s.port,
                                    host=s.host, on_handshake_failure=handshake_failed)
    try:
        url = await st.listener.start()
    except BaseException:
        st.listener = None
        raise
    st.listener_key, st.listener_error = _listener_key(cfg), None
    return url


async def stop_listener(emu: SpinnakerEmulator) -> None:
    st = state(emu)
    if st.listener is not None:
        await st.listener.stop()
        st.listener = None
    st.listener_key = None


async def sync_listener(emu: SpinnakerEmulator) -> str:
    """After a config reload: start, stop or rebind the x509 listener so that it matches
    ``auth.yaml`` (port, host, certificate files). Only for a listener the process owner
    started (:func:`start_listener`); a failure is kept for ``GET /__spinnaker/auth`` and the
    health answer, and the config stays applied."""
    st = state(emu)
    if not st.managed:
        return "not managed"
    cfg = config(emu)
    key = _listener_key(cfg)
    if st.listener is not None and key == st.listener_key and st.listener_error is None:
        return "unchanged"
    had = st.listener is not None
    await stop_listener(emu)
    st.listener_error = None
    if key is None:
        return "stopped" if had else "off"
    try:
        url = await start_listener(emu)
    except Exception as exc:  # noqa: BLE001 - reported, the config stays applied
        st.listener_error = f"{type(exc).__name__}: {exc}"
        log.warning("x509 listener not started after a config reload: %s", st.listener_error)
        return f"error: {st.listener_error}"
    return f"{'rebound' if had else 'started'} on {url}"
