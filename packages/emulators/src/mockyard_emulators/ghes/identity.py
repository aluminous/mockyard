"""Who is calling: identities derived from ``Authorization`` headers.

By default every credential is accepted. A token or Basic password that matches a configured
token selects its user; otherwise a Basic username that is a configured login selects that user;
otherwise the configured ``default_user`` (first user if unset). No header: anonymous.

Apps: a JWT (``Bearer``) authenticates as the app (kind ``app``); an installation token
(``ghs_...``, also as Basic ``x-access-token:<token>``) as ``<slug>[bot]`` (kind
``installation``). Credentials that claim to be one of those but are expired, revoked or
malformed give kind ``invalid`` (answered with 401).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from mockyard_emulators.ghes.config import GhesConfig, User
from mockyard_emulators.ghes.jwt import looks_like_jwt

IdentityKind = Literal["anonymous", "user", "installation", "app", "invalid"]


@dataclass(frozen=True)
class Identity:
    kind: IdentityKind
    login: str | None = None
    user_id: int | None = None
    scheme: str | None = None
    """``token``, ``bearer`` or ``basic`` (``None`` for anonymous)."""
    matched: str | None = None
    """How the login was chosen: ``token``, ``login`` or ``default``."""
    token: str | None = field(default=None, repr=False)
    scopes: tuple[str, ...] = ()
    site_admin: bool = False
    app_id: int | None = None
    installation_id: int | None = None
    permissions: tuple[tuple[str, str], ...] = ()
    """Installation token permissions (``(name, level)`` pairs)."""
    repository_ids: frozenset[int] | None = None
    """Installation token narrowed to these repositories (``None``: the whole installation)."""
    error: str | None = None
    """For kind ``invalid``: the 401 message."""

    @property
    def authenticated(self) -> bool:
        return self.kind in ("user", "installation")

    def permission(self, name: str) -> str | None:
        return dict(self.permissions).get(name)

    def fingerprint(self) -> str | None:
        if self.token is None:
            return None
        return hashlib.sha256(self.token.encode()).hexdigest()[:12]

    def to_event(self) -> dict[str, Any]:
        """For journal events. ``token`` is redacted by the journal (key name ``token``)."""
        out: dict[str, Any] = {"kind": self.kind}
        if self.login is not None:
            out["login"] = self.login
        if self.scheme is not None:
            out["scheme"] = self.scheme
            out["matched"] = self.matched
            out["token"] = self.token
            out["token_fingerprint"] = self.fingerprint()
        if self.app_id is not None:
            out["app_id"] = self.app_id
        if self.installation_id is not None:
            out["installation_id"] = self.installation_id
        if self.error is not None:
            out["error"] = self.error
        return out


ANONYMOUS = Identity("anonymous")


class CredentialResolver(Protocol):
    def app_identity(self, jwt: str, scheme: str) -> Identity: ...

    def installation_identity(self, token: str, scheme: str) -> Identity | None: ...


class Authenticator:
    def __init__(
        self,
        config: GhesConfig,
        user_ids: dict[str, int],
        resolver: CredentialResolver | None = None,
    ) -> None:
        self.resolver = resolver
        self._users = {u.login.lower(): u for u in config.users}
        self._tokens: dict[str, tuple[User, tuple[str, ...]]] = {}
        for u in config.users:
            for t in u.token_objects():
                self._tokens[t.value] = (u, tuple(t.scopes))
        default = config.default_user or config.users[0].login
        self._default = self._users[default.lower()]
        self._ids = user_ids

    def secrets(self) -> list[str]:
        return list(self._tokens)

    def _identity(
        self, user: User, scheme: str, matched: str, token: str | None, scopes: tuple[str, ...]
    ) -> Identity:
        return Identity(
            "user",
            login=user.login,
            user_id=self._ids.get(user.login.lower()),
            scheme=scheme,
            matched=matched,
            token=token,
            scopes=scopes or ("repo", "admin:org", "user", "workflow"),
            site_admin=user.site_admin,
        )

    def from_header(self, authorization: str | None) -> Identity:
        if not authorization or not authorization.strip():
            return ANONYMOUS
        scheme, _, value = authorization.strip().partition(" ")
        scheme = scheme.lower()
        value = value.strip()
        username: str | None = None
        if scheme == "basic":
            try:
                decoded = base64.b64decode(value, validate=False).decode("utf-8", "replace")
            except (binascii.Error, ValueError):
                decoded = ""
            username, _, secret = decoded.partition(":")
        elif scheme in ("token", "bearer"):
            secret = value
        else:
            scheme, secret = "token", authorization.strip()
        if self.resolver is not None and secret:
            if secret.startswith("ghs_"):
                found = self.resolver.installation_identity(secret, scheme)
                if found is not None:
                    return found
            elif scheme == "bearer" and looks_like_jwt(secret):
                return self.resolver.app_identity(secret, scheme)
        if secret in self._tokens:
            user, scopes = self._tokens[secret]
            return self._identity(user, scheme, "token", secret, scopes)
        if username and username.lower() in self._users:
            return self._identity(self._users[username.lower()], scheme, "login", secret, ())
        return self._identity(self._default, scheme, "default", secret or None, ())
