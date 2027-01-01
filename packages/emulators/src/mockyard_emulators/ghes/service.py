"""The emulator's model: accounts, repositories, ref changes; journal and domain events.

All state-changing operations go through :class:`GhesService` so that every change produces
the same reports: a journal event (``ghes.*``) with the repository entity snapshot, and typed
domain events on :attr:`GhesService.events`.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import logging
import secrets
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mockyard_emulators.core import EventSink, entity_path
from mockyard_emulators.ghes.apps import AppsService, AppState
from mockyard_emulators.ghes.checks import ChecksService
from mockyard_emulators.ghes.config import GhesConfig, source_bundle_rel
from mockyard_emulators.ghes.config import Repository as RepoConfig
from mockyard_emulators.ghes.domain import (
    CommitInfo,
    DomainEventBus,
    Origin,
    PersonInfo,
    Push,
    RefCreated,
    RefDeleted,
    RepoRef,
    RepositoryCreated,
    RepositoryDeleted,
    RepositoryUpdated,
)
from mockyard_emulators.ghes.gitexec import ZERO_SHA, GitBinary, kill_group
from mockyard_emulators.ghes.hooks import RefUpdate, install_hooks
from mockyard_emulators.ghes.identity import Authenticator, Identity
from mockyard_emulators.ghes.labels import LabelService
from mockyard_emulators.ghes.plumbing import Change, GitRepo, Person, RefConflict, format_iso
from mockyard_emulators.ghes.protection import ProtectionService
from mockyard_emulators.ghes.pullcommits import BranchUpdater
from mockyard_emulators.ghes.pulls import PullService
from mockyard_emulators.ghes.releases import ReleaseService
from mockyard_emulators.ghes.repohooks import RepoHookService
from mockyard_emulators.ghes.repos import (
    Baseline,
    BundleError,
    RepoMeta,
    RepoStore,
    check_bundle,
    legacy_node_id,
    seed_from_bundle,
)
from mockyard_emulators.ghes.reviews import ReviewService
from mockyard_emulators.ghes.webhooks import WebhookDispatcher

log = logging.getLogger(__name__)

MAX_PUSH_COMMITS = 2048
RESET_DRAIN_TIMEOUT = 5.0
"""Seconds a reset waits for in-flight git HTTP requests and writes before it kills the git
backends still running and goes on."""


@dataclass
class Account:
    login: str
    id: int
    type: str  # "User" | "Organization"
    name: str | None = None
    email: str | None = None
    site_admin: bool = False
    created_at: str = "2026-01-01T00:00:00Z"
    description: str | None = None
    members: list[str] | None = None
    default_branch: str = "main"
    app_slug: str | None = None

    @property
    def node_id(self) -> str:
        kind = {"User": "User", "Bot": "Bot"}.get(self.type, "Organization")
        return legacy_node_id(kind, self.id)


@dataclass
class _Counters:
    repo_id: int = 0
    unimplemented: int = 0
    unimplemented_seen: dict[str, int] = field(default_factory=dict)
    unimplemented_counts: dict[int, int] = field(default_factory=dict)


def now_iso() -> str:
    return format_iso(datetime.now(UTC))


class ServiceError(Exception):
    """Raised by service operations; REST maps ``status`` to a GitHub error body."""

    def __init__(self, status: int, message: str, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.errors = errors


class _Superseded(ServiceError):
    """Work admitted before a reset that started meanwhile: it must report nothing."""


class GhesService:
    def __init__(
        self,
        *,
        binary: GitBinary,
        data_dir: Path,
        sink: EventSink,
        config: GhesConfig | None = None,
        seed_root: Path | None = None,
        clock: Callable[[], str] = now_iso,
    ) -> None:
        self.binary = binary
        self.data_dir = data_dir
        self.sink = sink
        self.config = config or GhesConfig()
        self.seed_root = seed_root
        self.clock = clock
        self.store = RepoStore(binary, data_dir)
        self.events = DomainEventBus()
        self.accounts: dict[str, Account] = {}
        self.auth = Authenticator(self.config, {})
        self._counters = _Counters()
        self._request_seq = itertools.count(1)
        self._request_prefix = f"{secrets.randbelow(0xFFFF):04X}"
        self._reset_lock = asyncio.Lock()
        self.reset_drain_timeout = RESET_DRAIN_TIMEOUT
        self.generation = 0
        """Bumped when a reset starts: work admitted before it must not report afterwards."""
        self._open = asyncio.Event()
        self._open.set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._inflight = 0
        self.backends: set[asyncio.subprocess.Process] = set()
        """Running ``git http-backend`` children (the bridge adds and removes them)."""
        self.seeded_shas: dict[str, dict[str, str]] = {}
        self._cached_snapshots: dict[int, dict[str, Any]] = {}
        self._pristine_snapshots: dict[int, dict[str, Any]] | None = None
        self._baseline: Baseline | None = None
        self.apps = AppsService(self)
        self.pulls = PullService(self)
        self.webhooks = WebhookDispatcher(self)
        self.checks = ChecksService(self)
        self.protection = ProtectionService(self)  # branch protection
        self.reviews = ReviewService(self)
        self.repo_hooks = RepoHookService(self)  # organization and repository webhooks
        self.labels = LabelService(self)
        self.releases = ReleaseService(self)
        self.branch_updates = BranchUpdater(self)
        # Order matters: the dispatcher sees a Push before the PR tracker raises synchronize.
        self.events.subscribe(self.webhooks.handle)
        self.events.subscribe(self.pulls.on_push, ["push"])  # type: ignore[arg-type]
        self.events.subscribe(self.checks.on_push, ["push"])  # type: ignore[arg-type]
        self.events.subscribe(self.reviews.on_pull, ["pull_request"])  # type: ignore[arg-type]
        self._install_accounts(self._build_accounts(self.config, seed_root))

    # ------------------------------------------------------------------------- accounts

    def _build_accounts(
        self, cfg: GhesConfig, seed_root: Path | None
    ) -> tuple[dict[str, Account], dict[int, AppState], Authenticator]:
        """Accounts, App states and the authenticator for ``cfg``, built without changing
        anything (raises when an App key cannot be loaded); :meth:`_install_accounts` swaps."""
        used = {o.id for o in [*cfg.users, *cfg.organizations] if o.id is not None}
        counter = itertools.count(1)

        def next_id() -> int:
            while True:
                n = next(counter)
                if n not in used:
                    used.add(n)
                    return n

        accounts: dict[str, Account] = {}
        for u in cfg.users:
            accounts[u.login.lower()] = Account(
                u.login,
                u.id if u.id is not None else next_id(),
                "User",
                name=u.name,
                email=u.email,
                site_admin=u.site_admin,
                created_at=u.created_at,
            )
        for o in cfg.organizations:
            accounts[o.login.lower()] = Account(
                o.login,
                o.id if o.id is not None else next_id(),
                "Organization",
                name=o.name,
                description=o.description,
                created_at=o.created_at,
                members=o.members,
                default_branch=o.default_branch,
            )
        apps = AppsService.build(cfg, seed_root)
        for state in apps.values():
            accounts[state.bot_login.lower()] = Account(
                state.bot_login,
                state.bot_id,
                "Bot",
                name=state.bot_login,
                email=f"{state.bot_id}+{state.bot_login}@users.noreply.{cfg.enterprise.hostname}",
                created_at=state.config.created_at,
                app_slug=state.slug,
            )
        auth = Authenticator(
            cfg, {k: a.id for k, a in accounts.items() if a.type == "User"}, self.apps
        )
        return accounts, apps, auth

    def _install_accounts(
        self, built: tuple[dict[str, Account], dict[int, AppState], Authenticator]
    ) -> None:
        accounts, apps, auth = built
        self.apps.install(apps)
        for state in apps.values():
            if state.hook_secret:
                self.sink.register_secret(state.hook_secret)
        self.accounts = accounts
        self.auth = auth
        for secret in auth.secrets():
            self.sink.register_secret(secret)

    def account(self, login: str) -> Account | None:
        return self.accounts.get(login.lower())

    def user_by_email(self, email: str) -> Account | None:
        for a in self.accounts.values():
            if a.type == "User" and self.email_of(a).lower() == email.lower():
                return a
        return None

    def email_of(self, account: Account) -> str:
        return account.email or f"{account.login}@users.noreply.{self.config.enterprise.hostname}"

    def person_for(self, identity: Identity, date: str | None = None) -> Person:
        acct = self.account(identity.login) if identity.login else None
        if acct is None:
            return Person("ghost", "ghost@mockyard.invalid", date or self.clock())
        return Person(acct.name or acct.login, self.email_of(acct), date or self.clock())

    def next_request_id(self) -> str:
        n = next(self._request_seq)
        return f"{self._request_prefix}:{n:04X}:{n * 7919 % 0xFFFFFF:06X}:{n:06X}:{n:08X}"

    # --------------------------------------------------------------------------- access

    def can_read(self, repo: RepoMeta, identity: Identity) -> bool:
        if repo.visibility == "public":
            return True
        if identity.kind == "installation":
            return self.apps.identity_covers(identity, repo)
        if not identity.authenticated:
            return False
        if identity.site_admin or (identity.login or "").lower() == repo.owner.lower():
            return True
        owner = self.account(repo.owner)
        if owner and owner.type == "Organization" and owner.members is not None:
            return (identity.login or "").lower() in {m.lower() for m in owner.members}
        return True

    def can_write(
        self, repo: RepoMeta, identity: Identity, permission: str | tuple[str, ...] = "contents"
    ) -> bool:
        """Users: anyone who can read. Installations: the repository must be covered by the
        token and one of ``permission`` granted at ``write``."""
        if identity.kind == "installation":
            names = (permission,) if isinstance(permission, str) else permission
            return self.apps.identity_covers(identity, repo) and any(
                identity.permission(n) in ("write", "admin") for n in names
            )
        return identity.authenticated and self.can_read(repo, identity)

    # ---------------------------------------------------------------- work admission

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[int]:
        """Count one git HTTP request or write as in flight; yields :attr:`generation`. While
        a reset runs, new work waits here until it has finished."""
        while not self._open.is_set():
            await self._open.wait()
        self._inflight += 1
        self._idle.clear()
        try:
            yield self.generation
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._idle.set()

    def _check_generation(self, generation: int) -> None:
        if generation != self.generation:
            raise _Superseded(503, "The emulator was reset while this request was in progress.")

    async def _drain(self) -> None:
        """Stop admitting work, wait (bounded) for what is in flight, kill the git backends
        still running and give their requests a moment to unwind. Bumps :attr:`generation`
        first, so whatever finishes from here on reports nothing."""
        self.generation += 1
        self._open.clear()
        if await self._wait_idle(self.reset_drain_timeout):
            return
        log.warning("reset: %d request(s) still in flight after %gs; killing %d git backend(s)",
                    self._inflight, self.reset_drain_timeout, len(self.backends))
        for proc in list(self.backends):
            kill_group(proc)
        if not await self._wait_idle(min(self.reset_drain_timeout, 2.0)):
            log.warning("reset: going on with %d request(s) in flight", self._inflight)

    async def _wait_idle(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
        except TimeoutError:
            return False
        return True

    # ------------------------------------------------------------------- config / reset

    async def apply_config(self, config: GhesConfig, seed_root: Path | None) -> dict[str, Any]:
        """Switch to a new config: a new baseline. The baseline is built (and every seed
        checked) before anything changes, so a config whose seeds fail is rejected and the
        current one stays in place. So are the accounts and Apps (an App key file that cannot
        be loaded rejects the config the same way)."""
        accounts = self._build_accounts(config, seed_root)
        baseline, seeded = await self._build_baseline(config, seed_root)
        try:
            self.config = config
            self.seed_root = seed_root
            self._install_accounts(accounts)
            async with self._reset_lock:
                self._baseline = baseline
                self.seeded_shas = seeded
                self._pristine_snapshots = None
                try:
                    await self._drain()
                    await self._reset_locked()
                finally:
                    self._open.set()
        except BaseException:
            if self._baseline is not baseline:
                await asyncio.to_thread(_rmtree, baseline.root)
            raise
        self.publish_baseline()
        return {"users": len(config.users), "repositories": len(config.repositories)}

    async def reset(self) -> None:
        """Restore exactly the seeded state (repositories, ids, counters). Emits nothing but
        ``ghes.reset``; call :meth:`publish_baseline` (after an epoch bump) for the entities.

        The seeded repositories are built once per baseline into a read-only object store
        under ``<data>/pristine/<id>/``; each live repository borrows its objects from there
        (git alternates) and holds only what was written after the baseline. A reset deletes
        the live repositories and copies back each seeded one's skeleton (HEAD, config, refs,
        the alternates file): its cost depends on the number of refs, not on the history."""
        async with self._reset_lock:
            try:
                await self._drain()
                await self._reset_locked()
            finally:
                self._open.set()

    async def _reset_locked(self) -> None:
        await asyncio.to_thread(install_hooks, self.store.hooks_dir)
        await self.webhooks.reset()
        self.apps.reset()
        self.pulls.reset()
        self.checks.reset()
        self.reviews.reset()
        self.labels.reset()
        self.releases.reset()
        self.branch_updates.reset()
        if self._baseline is None:
            self._baseline, self.seeded_shas = await self._build_baseline(
                self.config, self.seed_root
            )
            self._pristine_snapshots = None
        baseline = self._baseline
        await self.store.wipe()
        self._counters = _Counters()
        for rc in self.config.repositories:
            owner = self.account(rc.owner)
            assert owner is not None
            meta = self._new_meta(
                owner, rc.name, rc.visibility or "public", rc.default_branch, rc.created_at
            )
            meta.description = rc.description
            meta.homepage = rc.homepage
            meta.topics = list(rc.topics)
            await self.store.restore(meta, baseline)
        self.protection.reset(self.config)
        self.repo_hooks.reset(self.config)
        if self._pristine_snapshots is None:
            await self.refresh_snapshots()
            self._pristine_snapshots = copy.deepcopy(self._cached_snapshots)
            # Live repositories now borrow from this baseline only: drop older ones (also
            # whatever a previous process left under <data>/pristine/).
            await asyncio.to_thread(_drop_other_baselines, baseline.root)
        else:
            self._cached_snapshots = copy.deepcopy(self._pristine_snapshots)
        self.sink.emit(
            "ghes.reset",
            {"repositories": [r.full_name for r in self.store.all()]},
        )

    def seed_bundle_path(self, rc: RepoConfig, seed_root: Path | None) -> Path | None:
        """The bundle file a repository is seeded from, or ``None`` (folder seed / empty).

        For ``seed_bundle`` the configured file; for ``source`` the bundle Mockyard generates
        under ``config/ghes/source-bundles/`` (it must be there: a missing one rejects the
        config, saying what to run)."""
        if rc.source is not None:
            rel = source_bundle_rel(rc.owner, rc.name)
            if seed_root is None:
                raise ValueError(
                    f"repository {rc.owner}/{rc.name}: source given but no config directory"
                )
            path = seed_root / rel
            if not path.is_file():
                raise ValueError(
                    f"repository {rc.owner}/{rc.name}: the bundle of its source ({rc.source}) "
                    f"is missing: ghes/{rel}. Mockyard writes it from the lock and the fetch "
                    "cache: run `mockyard lock update -f <topology>` (if the repository is not "
                    "locked yet), then `mockyard config push` (or `up`/`wire`); for `mockyard "
                    "serve` or the local test backend, serve a folder written by `mockyard "
                    "config export -f <topology> -o <folder>`"
                )
            return path
        if rc.seed_bundle is None:
            return None
        if seed_root is None:
            raise ValueError(
                f"repository {rc.owner}/{rc.name}: seed_bundle given but no config directory"
            )
        return seed_root / rc.seed_bundle

    async def _build_baseline(
        self, config: GhesConfig, seed_root: Path | None
    ) -> tuple[Baseline, dict[str, dict[str, str]]]:
        """Seed every configured repository into a new baseline directory. Raises (and leaves
        nothing behind) when a seed is unusable."""
        seeds: list[tuple[RepoConfig, Path | None, Path | None]] = []
        for rc in config.repositories:
            bundle = self.seed_bundle_path(rc, seed_root)
            seed_dir = None
            if rc.seed is not None:
                if seed_root is None:
                    raise ValueError(f"{rc.owner}/{rc.name}: seed given but no config directory")
                seed_dir = seed_root / rc.seed
            if bundle is not None:
                try:
                    await asyncio.to_thread(check_bundle, bundle, rc.default_branch)
                except BundleError as exc:
                    raise ValueError(f"repository {rc.owner}/{rc.name}: {exc}") from exc
            seeds.append((rc, seed_dir, bundle))
        pristine = self.data_dir / "pristine"
        await asyncio.to_thread(pristine.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(self.store.tmp_dir.mkdir, parents=True, exist_ok=True)
        root = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="baseline-", dir=pristine))
        baseline = Baseline(root)
        seeded: dict[str, dict[str, str]] = {}
        try:
            for rc, seed_dir, bundle in seeds:
                repo, base = await self.store.init_baseline_repo(
                    baseline, rc.owner, rc.name, rc.default_branch
                )
                if bundle is not None:
                    try:
                        await seed_from_bundle(
                            self.binary, repo.path, bundle, default_branch=rc.default_branch
                        )
                    except BundleError as exc:
                        raise ValueError(f"repository {rc.owner}/{rc.name}: {exc}") from exc
                else:
                    await self.store.seed_tree(
                        repo, rc.default_branch, seed_dir, rc.seed_message, rc.branches,
                        rc.created_at,
                    )
                seeded[f"{rc.owner}/{rc.name}"] = {r.name: r.sha for r in await repo.refs()}
                await self.store.finish_baseline_repo(baseline, rc.owner, rc.name, base)
        except BaseException:
            await asyncio.to_thread(_rmtree, root)
            raise
        return baseline, seeded

    def _new_meta(
        self, owner: Account, name: str, visibility: str, default_branch: str, created_at: str
    ) -> RepoMeta:
        self._counters.repo_id += 1
        return RepoMeta(
            id=self._counters.repo_id,
            owner=owner.login,
            owner_id=owner.id,
            owner_type="User" if owner.type == "User" else "Organization",
            name=name,
            visibility=visibility,
            default_branch=default_branch,
            created_at=created_at,
            updated_at=created_at,
            pushed_at=created_at,
        )

    def publish_baseline(self) -> None:
        """Emit a snapshot of every repository (the reset protocol's baseline step)."""
        for repo in self.store.all():
            self.sink.emit(
                "ghes.repo.baseline",
                {"repo": repo.full_name},
                entity=self.repo_entity(repo),
                state=self._cached_snapshots.get(repo.id) or repo.summary(),
            )

    async def refresh_snapshots(self) -> None:
        self._cached_snapshots = {r.id: await self.snapshot(r) for r in self.store.all()}

    # ------------------------------------------------------------------------ snapshots

    @staticmethod
    def repo_entity(repo: RepoMeta) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name)

    async def snapshot(self, repo: RepoMeta) -> dict[str, Any]:
        refs = await self.store.git(repo).refs()
        state = repo.summary()
        state["refs"] = {r.name: r.sha for r in refs if not r.name.startswith("refs/pull/")}
        state["branches"] = {
            r.name[len("refs/heads/") :]: {"sha": r.sha, "subject": r.subject}
            for r in refs
            if r.name.startswith("refs/heads/")
        }
        state["tags"] = {
            r.name[len("refs/tags/") :]: {"sha": r.sha, "commit": r.target}
            for r in refs
            if r.name.startswith("refs/tags/")
        }
        protection = self.protection.summary(repo)  # only when a branch is protected
        if protection:
            state["protection"] = protection
        return state

    async def emit_repo(
        self, kind: str, repo: RepoMeta, data: dict[str, Any], correlation: str | None = None,
        generation: int | None = None,
    ) -> None:
        """Snapshot and emit; with ``generation``, emit nothing (raise) once a reset started."""
        state = await self.snapshot(repo)
        if generation is not None:
            self._check_generation(generation)
        self._cached_snapshots[repo.id] = state
        self.sink.emit(
            kind, data, entity=self.repo_entity(repo), state=state, correlation=correlation
        )

    # ------------------------------------------------------------------- repositories

    async def create_repo(
        self,
        owner: Account,
        name: str,
        *,
        identity: Identity,
        visibility: str = "public",
        description: str | None = None,
        homepage: str | None = None,
        default_branch: str | None = None,
        auto_init: bool = False,
        request_id: str | None = None,
        origin: Origin = "rest",
    ) -> RepoMeta:
        if self.store.get(owner.login, name) is not None:
            raise ServiceError(
                422,
                "Repository creation failed.",
                [
                    {
                        "resource": "Repository",
                        "code": "custom",
                        "field": "name",
                        "message": "name already exists on this account",
                    }
                ],
            )
        branch = default_branch or owner.default_branch or "main"
        created = self.clock()
        meta = self._new_meta(owner, name, visibility, branch, created)
        meta.description = description
        meta.homepage = homepage
        await self.store.create(meta)
        if auto_init:
            readme = f"# {name}\n" + (f"{description}\n" if description else "")
            person = self.person_for(identity)
            repo = self.store.git(meta)
            tree = await repo.build_tree(None, [Change("README.md", content=readme.encode())])
            sha = await repo.commit_tree(tree, [], "Initial commit\n", person, person)
            await repo.update_ref(f"refs/heads/{branch}", sha, None)
        ref = RepoRef(meta.id, meta.owner, meta.name)
        await self.emit_repo(
            "ghes.repo.created",
            meta,
            {"repo": meta.full_name, "actor": identity.to_event(), "request_id": request_id},
        )
        await self.events.publish(RepositoryCreated(ref, identity, origin, request_id))
        if auto_init:
            sha = await self.store.git(meta).ref_sha(f"refs/heads/{branch}")
            assert sha is not None
            async with self.admit() as gen, self.store.lock(meta):
                await self._after_updates(
                    meta,
                    [RefUpdate(f"refs/heads/{branch}", ZERO_SHA, sha)],
                    identity,
                    origin,
                    request_id,
                    generation=gen,
                )
        return meta

    async def delete_repo(
        self, repo: RepoMeta, identity: Identity, request_id: str | None
    ) -> None:
        async with self.admit() as gen, self.store.lock(repo):
            self._check_generation(gen)
            await self.store.delete(repo)
        self.pulls.drop_repo(repo)
        self.checks.drop_repo(repo)
        self.protection.drop_repo(repo)
        self.reviews.drop_repo(repo)
        self.repo_hooks.drop_repo(repo)
        self.labels.drop_repo(repo)
        self.releases.drop_repo(repo)
        self._cached_snapshots.pop(repo.id, None)
        self.sink.emit(
            "ghes.repo.deleted",
            {"repo": repo.full_name, "actor": identity.to_event(), "request_id": request_id},
            entity=self.repo_entity(repo),
            deleted=True,
        )
        await self.events.publish(
            RepositoryDeleted(RepoRef(repo.id, repo.owner, repo.name), identity, "rest", request_id)
        )

    async def update_repo(
        self,
        repo: RepoMeta,
        changes: dict[str, Any],
        identity: Identity,
        request_id: str | None,
    ) -> RepoMeta:
        async with self.admit() as gen, self.store.lock(repo):
            self._check_generation(gen)
            old_entity = self.repo_entity(repo)
            applied: dict[str, Any] = {}
            if "default_branch" in changes and changes["default_branch"] != repo.default_branch:
                branch = changes["default_branch"]
                if await self.store.git(repo).ref_sha(f"refs/heads/{branch}") is None:
                    raise ServiceError(
                        422,
                        "Validation Failed",
                        [
                            {
                                "resource": "Repository",
                                "code": "invalid",
                                "field": "default_branch",
                                "message": f"The branch {branch} was not found.",
                            }
                        ],
                    )
                await self.store.set_head(repo, branch)
                applied["default_branch"] = {"from": repo.default_branch}
                repo.default_branch = branch
            for key in ("description", "homepage", "archived", "has_issues", "has_wiki",
                        "has_projects"):
                if key in changes and changes[key] != getattr(repo, key):
                    applied[key] = {"from": getattr(repo, key)}
                    setattr(repo, key, changes[key])
            if "visibility" in changes and changes["visibility"] != repo.visibility:
                applied["visibility"] = {"from": repo.visibility}
                repo.visibility = changes["visibility"]
            renamed = False
            if "name" in changes and changes["name"] != repo.name:
                if self.store.get(repo.owner, changes["name"]) is not None:
                    raise ServiceError(
                        422,
                        "Validation Failed",
                        [
                            {
                                "resource": "Repository",
                                "code": "custom",
                                "field": "name",
                                "message": "name already exists on this account",
                            }
                        ],
                    )
                applied["name"] = {"from": repo.name}
                await self.store.rename(repo, changes["name"])
                renamed = True
            if applied:
                repo.updated_at = self.clock()
        if renamed:
            self.sink.emit(
                "ghes.repo.renamed",
                {"from": old_entity, "repo": repo.full_name},
                entity=old_entity,
                deleted=True,
            )
        if applied:
            await self.emit_repo(
                "ghes.repo.updated",
                repo,
                {"repo": repo.full_name, "changes": applied, "actor": identity.to_event(),
                 "request_id": request_id},
            )
            await self.events.publish(
                RepositoryUpdated(
                    RepoRef(repo.id, repo.owner, repo.name), identity, "rest", request_id,
                    changes=applied,
                )
            )
        return repo

    # -------------------------------------------------------------------- ref changes

    async def set_ref(
        self,
        repo: RepoMeta,
        ref: str,
        new: str | None,
        *,
        expected_old: str | None,
        identity: Identity,
        request_id: str | None,
        force: bool = True,
        enforce_protection: bool = True,
    ) -> RefUpdate:
        """Create/move (``new``) or delete (``new`` None) one ref, as the REST API does.
        ``enforce_protection=False``: the emulator's own merges (not pushes)."""
        git = self.store.git(repo)
        async with self.admit() as gen, self.store.lock(repo):
            self._check_generation(gen)
            current = await git.ref_sha(ref)
            if expected_old is not None and current != expected_old:
                raise ServiceError(409, "Reference update failed")
            if enforce_protection:  # branch protection (mockyard_emulators.ghes.protection)
                await self.protection.check_update(repo, ref, current, new, identity)
            if new is None:
                if current is None:
                    raise ServiceError(422, "Reference does not exist")
                try:
                    await git.delete_ref(ref, current)
                except RefConflict as exc:
                    raise ServiceError(409, "Reference update failed") from exc
                update = RefUpdate(ref, current, ZERO_SHA)
            else:
                if (
                    not force
                    and current is not None
                    and not await git.is_ancestor(current, new)
                ):
                    raise ServiceError(422, "Update is not a fast forward")
                try:
                    await git.update_ref(ref, new, current)
                except RefConflict as exc:
                    raise ServiceError(409, "Reference update failed") from exc
                update = RefUpdate(ref, current or ZERO_SHA, new)
            await self._after_updates(repo, [update], identity, "rest", request_id,
                                      generation=gen)
        return update

    async def commit_changes(
        self,
        repo: RepoMeta,
        branch: str,
        changes: list[Change],
        message: str,
        *,
        author: Person,
        committer: Person,
        identity: Identity,
        request_id: str | None,
        check: Callable[[GitRepo, str | None], Any] | None = None,
    ) -> str:
        """One commit on ``branch`` (created when the repository is empty), CAS-moved."""
        git = self.store.git(repo)
        ref = f"refs/heads/{branch}"
        async with self.admit() as gen, self.store.lock(repo):
            self._check_generation(gen)
            parent = await git.ref_sha(ref)
            if parent is None and not await git.is_empty():
                raise ServiceError(404, f"Branch {branch} not found")
            if check is not None:
                result = check(git, parent)
                if asyncio.iscoroutine(result):
                    await result
            base_tree = (await git.read_commit(parent)).tree if parent else None
            tree = await git.build_tree(base_tree, changes)
            msg = message if message.endswith("\n") else message + "\n"
            sha = await git.commit_tree(tree, [parent] if parent else [], msg, author, committer)
            # branch protection (mockyard_emulators.ghes.protection); the contents API answers 409
            await self.protection.check_update(repo, ref, parent, sha, identity, status=409)
            try:
                await git.update_ref(ref, sha, parent)
            except RefConflict as exc:
                raise ServiceError(409, f"{ref} was updated concurrently") from exc
            await self._after_updates(
                repo, [RefUpdate(ref, parent or ZERO_SHA, sha)], identity, "rest", request_id,
                generation=gen,
            )
        return sha

    async def process_push(
        self,
        repo: RepoMeta,
        updates: list[RefUpdate],
        identity: Identity,
        request_id: str,
        generation: int | None = None,
    ) -> None:
        """Report ref updates applied by ``git receive-pack`` (from the post-receive hook).
        ``generation`` is the one the git request was admitted in (:meth:`admit`): when a reset
        has started since, the push is dropped (its commits are gone)."""
        if not updates:
            return
        gen = self.generation if generation is None else generation
        async with self.store.lock(repo):
            try:
                await self._after_updates(repo, updates, identity, "git", request_id,
                                          generation=gen)
            except _Superseded:
                log.info("push %s to %s dropped: the emulator was reset", request_id,
                         repo.full_name)

    async def _after_updates(
        self,
        repo: RepoMeta,
        updates: list[RefUpdate],
        identity: Identity,
        origin: Origin,
        request_id: str | None,
        *,
        generation: int,
    ) -> None:
        """Compute push details, emit the journal event + entity, publish domain events.
        Caller holds the repository lock. Reports nothing (raises) once a reset has started
        after ``generation``."""
        self._check_generation(generation)
        git = self.store.git(repo)
        now = self.clock()
        repo.pushed_at = now
        current = {r.name: r.sha for r in await git.refs()
                   if not r.name.startswith("refs/pull/")}
        pushed = {u.ref for u in updates}
        exclude = [sha for name, sha in current.items() if name not in pushed]
        exclude += [u.old for u in updates if u.old != ZERO_SHA]
        reports: list[dict[str, Any]] = []
        domain: list[Any] = []
        ref_obj = RepoRef(repo.id, repo.owner, repo.name)
        for u in updates:
            created = u.old == ZERO_SHA
            deleted = u.new == ZERO_SHA
            forced = False
            commits: list[CommitInfo] = []
            truncated = False
            if not deleted:
                if not created:
                    forced = not await git.is_ancestor(u.old, u.new)
                if await git.object_type(u.new) in ("commit", "tag"):
                    commits, truncated = await self._new_commits(git, u.new, exclude)
            head = None
            if not deleted and await git.object_type(u.new) == "commit":
                head = commits[-1] if commits and commits[-1].sha == u.new else (
                    (await self._commit_infos(git, [u.new]))[0]
                )
            reports.append(
                {
                    "ref": u.ref,
                    "before": u.old,
                    "after": u.new,
                    "created": created,
                    "deleted": deleted,
                    "forced": forced,
                    "commits": [c.sha for c in commits],
                    "commits_truncated": truncated,
                }
            )
            if created:
                domain.append(RefCreated(ref_obj, identity, origin, request_id, ref=u.ref,
                                         sha=u.new))
            if deleted:
                domain.append(RefDeleted(ref_obj, identity, origin, request_id, ref=u.ref,
                                         sha=u.old))
            domain.append(
                Push(
                    ref_obj,
                    identity,
                    origin,
                    request_id,
                    ref=u.ref,
                    before=u.old,
                    after=u.new,
                    created=created,
                    deleted=deleted,
                    forced=forced,
                    commits=tuple(commits),
                    commits_truncated=truncated,
                    head_commit=head,
                )
            )
        await self.emit_repo(
            "ghes.push",
            repo,
            {
                "repo": repo.full_name,
                "origin": origin,
                "pusher": identity.to_event(),
                "request_id": request_id,
                "updates": reports,
            },
            correlation=request_id,
            generation=generation,
        )
        for event in domain:
            self._check_generation(generation)
            await self.events.publish(event)

    async def _new_commits(
        self, git: GitRepo, new: str, exclude: list[str]
    ) -> tuple[list[CommitInfo], bool]:
        args = [f"--max-count={MAX_PUSH_COMMITS + 1}", new]
        nots = sorted({e for e in exclude if e != new})
        if nots:
            args += ["--not", *nots]
        shas = await git.rev_list(*args)
        truncated = len(shas) > MAX_PUSH_COMMITS
        shas = list(reversed(shas[:MAX_PUSH_COMMITS]))
        return await self._commit_infos(git, shas), truncated

    async def _commit_infos(self, git: GitRepo, shas: list[str]) -> list[CommitInfo]:
        if not shas:
            return []
        data = await git.read_commits(shas)
        changes = await self._name_status(git, shas)
        out = []
        for c in data:
            added, removed, modified = changes.get(c.sha, ((), (), ()))
            out.append(
                CommitInfo(
                    c.sha,
                    c.tree,
                    c.message,
                    PersonInfo(c.author.name, c.author.email, c.author.date),
                    PersonInfo(c.committer.name, c.committer.email, c.committer.date),
                    added,
                    removed,
                    modified,
                )
            )
        return out

    @staticmethod
    async def _name_status(
        git: GitRepo, shas: list[str]
    ) -> dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]]:
        out = await git.git.run(
            "diff-tree", "--stdin", "-r", "--root", "--name-status", "-z", "-M",
            input=("\n".join(shas) + "\n").encode(),
        )
        result: dict[str, tuple[list[str], list[str], list[str]]] = {}
        wanted = set(shas)
        current: tuple[list[str], list[str], list[str]] | None = None
        tokens = out.split(b"\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i].decode("utf-8", "surrogateescape").strip("\n")
            i += 1
            if not tok:
                continue
            if tok in wanted and (current is None or tok not in result):
                current = result.setdefault(tok, ([], [], []))
                continue
            if current is None:
                continue
            code = tok[0]
            if code in "RC":
                old, new = tokens[i].decode(), tokens[i + 1].decode()
                i += 2
                if code == "R":
                    current[1].append(old)
                current[0].append(new)
            else:
                path = tokens[i].decode("utf-8", "surrogateescape")
                i += 1
                {"A": current[0], "D": current[1]}.get(code, current[2]).append(path)
        return {k: (tuple(a), tuple(r), tuple(m)) for k, (a, r, m) in result.items()}

    # ------------------------------------------------------------------- unimplemented

    def record_unimplemented(
        self,
        method: str,
        path: str,
        operation_id: str | None,
        identity: Identity,
        request_id: str,
    ) -> int:
        key = f"{method} {operation_id or path}"
        seen = self._counters.unimplemented_seen
        if key not in seen:
            self._counters.unimplemented += 1
            seen[key] = self._counters.unimplemented
        n = seen[key]
        count = self._counters.unimplemented_counts.get(n, 0) + 1
        self._counters.unimplemented_counts[n] = count
        self.sink.emit(
            "ghes.api.unimplemented",
            {"method": method, "path": path, "operation_id": operation_id,
             "request_id": request_id},
            entity=entity_path("ghes", "unimplemented", n),
            state={
                "n": n,
                "count": count,
                "method": method,
                "operation_id": operation_id,
                "last_path": path,
                "last_identity": identity.to_event(),
                "last_request_id": request_id,
            },
        )
        return n


def _rmtree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _drop_other_baselines(keep: Path) -> None:
    for entry in keep.parent.iterdir():
        if entry != keep:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
