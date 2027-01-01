"""GitHub Apps: JWT authentication, installations, installation access tokens.

Enterprise-owned apps and enterprise installations: the 3.16 description has no
enterprise-specific App endpoints; it models them through ``integration.owner`` (oneOf
``simple-user``, ``enterprise``) and ``installation.account`` (anyOf ``simple-user``,
``enterprise``). The emulator represents both in config (``owner``/``account`` equal to the
enterprise slug) and renders the ``enterprise`` object there; such an installation covers every
repository of the appliance (``all``) or the listed ones (``selected``).
"""

from __future__ import annotations

import secrets
import string
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard_emulators.ghes.config import App, AppInstallation, GhesConfig
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.jwt import JwtError, check_times, decode, load_public_key, verify_rs256

if TYPE_CHECKING:
    from mockyard_emulators.ghes.repos import RepoMeta
    from mockyard_emulators.ghes.service import GhesService

TOKEN_LIFETIME = 3600
BOT_ID_BASE = 1_000_000
BAD_CREDENTIALS = "Bad credentials"
PERMISSION_RANK = {"read": 1, "write": 2, "admin": 3}


@dataclass
class InstallationToken:
    token: str
    app_id: int
    installation_id: int
    created_at: float
    expires_at: float
    permissions: dict[str, str]
    repository_ids: frozenset[int] | None
    revoked: bool = False


@dataclass
class AppState:
    config: App
    hook_url: str | None
    hook_secret: str | None
    hook_content_type: str
    hook_insecure_ssl: str
    public_key: tuple[int, int] | None = None
    installations: dict[int, AppInstallation] = field(default_factory=dict)

    @property
    def id(self) -> int:
        return self.config.id

    @property
    def slug(self) -> str:
        return self.config.slug

    @property
    def bot_login(self) -> str:
        return f"{self.config.slug}[bot]"

    @property
    def bot_id(self) -> int:
        return BOT_ID_BASE + self.config.id

    @property
    def hook_id(self) -> int:
        return self.config.hook_id or 10_000 + self.config.id


class AppsService:
    def __init__(self, service: GhesService, clock: Callable[[], float] = time.time) -> None:
        self.svc = service
        self.clock = clock
        self.apps: dict[int, AppState] = {}
        self.tokens: dict[str, InstallationToken] = {}

    # -------------------------------------------------------------------- configuration

    @staticmethod
    def build(config: GhesConfig, seed_root: Path | None) -> dict[int, AppState]:
        """The App states of ``config`` (nothing is changed). Raises ``ValueError`` naming the
        App and the key file when a ``public_key`` cannot be read or parsed."""
        apps: dict[int, AppState] = {}
        for app in config.apps:
            key = None
            if app.public_key:
                text = app.public_key
                source = "public_key"
                if "BEGIN" not in text and seed_root is not None:
                    path = seed_root / text
                    source = f"public_key file {path}"
                    try:
                        text = path.read_text()
                    except (OSError, UnicodeDecodeError) as exc:
                        raise ValueError(f"app {app.slug}: {source} cannot be read: {exc}") from exc
                try:
                    key = load_public_key(text)
                except (ValueError, IndexError) as exc:
                    raise ValueError(f"app {app.slug}: {source}: {exc}") from exc
            state = AppState(app, app.webhook.url, app.webhook.secret, app.webhook.content_type,
                             app.webhook.insecure_ssl, key)
            state.installations = {i.id: i for i in app.installations}
            apps[app.id] = state
        return apps

    def install(self, apps: dict[int, AppState]) -> None:
        """Switch to App states made by :meth:`build`."""
        self.apps = apps
        self.reset()

    def reset(self) -> None:
        self.tokens.clear()
        for state in self.apps.values():
            hook = state.config.webhook
            state.hook_url, state.hook_secret = hook.url, hook.secret
            state.hook_content_type, state.hook_insecure_ssl = hook.content_type, hook.insecure_ssl

    def by_ref(self, ref: str) -> AppState | None:
        for state in self.apps.values():
            if ref in (str(state.id), state.config.effective_client_id()):
                return state
        return None

    def installation(self, installation_id: int) -> tuple[AppState, AppInstallation] | None:
        for state in self.apps.values():
            inst = state.installations.get(installation_id)
            if inst is not None:
                return state, inst
        return None

    def is_enterprise(self, login: str) -> bool:
        return login.lower() == self.svc.config.enterprise.slug.lower()

    # ------------------------------------------------------------------- authentication

    def app_identity(self, jwt: str, scheme: str) -> Identity:
        def invalid(message: str) -> Identity:
            return Identity("invalid", scheme=scheme, matched="jwt", token=jwt, error=message)

        try:
            parsed = decode(jwt)
            check_times(parsed.claims, self.clock())
        except JwtError as exc:
            return invalid(str(exc))
        iss = parsed.claims.get("iss")
        state = self.by_ref(str(iss)) if iss is not None else None
        if state is None:
            return invalid("Integration not found")
        if self.svc.config.auth.strict:
            if parsed.header.get("alg") != "RS256" or state.public_key is None or not (
                verify_rs256(state.public_key, parsed.signing_input, parsed.signature)
            ):
                return invalid("A JSON web token could not be decoded")
        return Identity(
            "app",
            login=state.slug,
            scheme=scheme,
            matched="jwt",
            token=jwt,
            app_id=state.id,
        )

    def installation_identity(self, token: str, scheme: str) -> Identity | None:
        tok = self.tokens.get(token)
        if tok is None or tok.revoked or tok.expires_at <= self.clock():
            return Identity("invalid", scheme=scheme, matched="installation", token=token,
                            error=BAD_CREDENTIALS)
        state = self.apps[tok.app_id]
        return Identity(
            "installation",
            login=state.bot_login,
            user_id=state.bot_id,
            scheme=scheme,
            matched="installation",
            token=token,
            scopes=(),
            app_id=tok.app_id,
            installation_id=tok.installation_id,
            permissions=tuple(sorted(tok.permissions.items())),
            repository_ids=tok.repository_ids,
        )

    # --------------------------------------------------------------------- coverage

    def covers(self, inst: AppInstallation, repo: RepoMeta) -> bool:
        account = inst.account.lower()
        if not self.is_enterprise(account) and repo.owner.lower() != account:
            return False
        if inst.repository_selection == "all":
            return True
        wanted = {
            (n if "/" in n else f"{inst.account}/{n}").lower() for n in inst.repositories
        }
        return repo.full_name.lower() in wanted

    def installation_repos(self, inst: AppInstallation) -> list[RepoMeta]:
        return [r for r in self.svc.store.all() if self.covers(inst, r)]

    def installations_for(self, repo: RepoMeta) -> list[tuple[AppState, AppInstallation]]:
        out = []
        for state in self.apps.values():
            for inst in state.installations.values():
                if self.covers(inst, repo):
                    out.append((state, inst))
        return out

    def identity_covers(self, identity: Identity, repo: RepoMeta) -> bool:
        if identity.installation_id is None:
            return False
        found = self.installation(identity.installation_id)
        if found is None or not self.covers(found[1], repo):
            return False
        return identity.repository_ids is None or repo.id in identity.repository_ids

    # ------------------------------------------------------------------------- tokens

    def mint(
        self, state: AppState, inst: AppInstallation, body: dict[str, Any]
    ) -> tuple[InstallationToken, list[RepoMeta] | None]:
        """Raises ``ValueError`` with GitHub's 422 message for impossible narrowing."""
        from mockyard_emulators.ghes.service import ServiceError

        covered = self.installation_repos(inst)
        names = body.get("repositories")
        ids = body.get("repository_ids")
        selected: list[RepoMeta] | None = None
        if names is not None or ids is not None:
            if not isinstance(names or [], list) or not isinstance(ids or [], list):
                raise ServiceError(422, "Invalid request.\n\nrepositories must be an array.")
            by_name = {r.name.lower(): r for r in covered} | {
                r.full_name.lower(): r for r in covered
            }
            by_id = {r.id: r for r in covered}
            chosen: dict[int, RepoMeta] = {}
            for n in names or []:
                r = by_name.get(str(n).lower())
                if r is None:
                    raise ServiceError(422, "There is at least one repository that does not "
                                            "exist or is not accessible to the parent "
                                            "installation.")
                chosen[r.id] = r
            for i in ids or []:
                r = by_id.get(i) if isinstance(i, int) else None
                if r is None:
                    raise ServiceError(422, "There is at least one repository that does not "
                                            "exist or is not accessible to the parent "
                                            "installation.")
                chosen[r.id] = r
            selected = sorted(chosen.values(), key=lambda r: r.id)
        granted = dict(state.config.permissions)
        requested = body.get("permissions")
        permissions = granted
        if requested is not None:
            if not isinstance(requested, dict):
                raise ServiceError(422, "Invalid request.\n\npermissions must be an object.")
            permissions = {}
            for name, level in requested.items():
                have = granted.get(name)
                if have is None or PERMISSION_RANK.get(str(level), 99) > PERMISSION_RANK[have]:
                    raise ServiceError(422, "The permissions requested are not granted to this "
                                            "installation.")
                permissions[name] = str(level)
        alphabet = string.ascii_letters + string.digits
        value = "ghs_" + "".join(secrets.choice(alphabet) for _ in range(36))
        now = self.clock()
        token = InstallationToken(
            value,
            state.id,
            inst.id,
            now,
            now + TOKEN_LIFETIME,
            permissions,
            frozenset(r.id for r in selected) if selected is not None else None,
        )
        self.tokens[value] = token
        self.svc.sink.register_secret(value)
        return token, selected

    def revoke(self, value: str) -> None:
        tok = self.tokens.get(value)
        if tok is not None:
            tok.revoked = True
