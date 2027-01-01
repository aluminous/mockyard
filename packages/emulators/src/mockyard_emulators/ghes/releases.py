"""Releases: model, tag creation, ``latest``, ``release`` webhooks, generated notes.

A release names a tag. Publishing a release (create with ``draft: false``, or an update that
publishes a draft or changes the tag) whose tag does not exist creates it as a lightweight
tag at ``target_commitish`` (default: the default branch), through the same path as a REST ref
create (``create`` and ``push`` webhooks); a draft creates no tag. An existing tag (lightweight
or annotated) is used as it is and ``target_commitish`` is then ignored. Deleting a release
keeps its tag. ``created_at`` is the date of the release's commit, as the description says.

Latest: a published full release with ``make_latest: true`` (the default) becomes the
repository's latest; ``false`` leaves the latest as it is; ``legacy`` (and losing the latest
by deletion, unpublishing or turning it into a pre-release) picks the published full release
with the newest ``created_at``, then the higher version number.

Webhooks (``release``, to Apps subscribed to it): ``created`` (a draft saved, or a release
published without being a draft first), ``published`` (published, also from a draft),
``released`` (a full release published, or a pre-release turned into one), ``prereleased``
(a pre-release published, or a published release turned into one), ``edited`` (name, body,
tag name or make-latest changed, with ``changes``), ``unpublished`` (made a draft again),
``deleted``. One API call raises them in that order.
"""

from __future__ import annotations

import copy
import itertools
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from mockyard_emulators.core import entity_path
from mockyard_emulators.ghes.domain import DomainEvent, RepoRef
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id

if TYPE_CHECKING:
    from mockyard_emulators.ghes.pulls import PullRequest
    from mockyard_emulators.ghes.rest.render import Renderer
    from mockyard_emulators.ghes.service import GhesService
    from mockyard_emulators.ghes.webhooks import WebhookDispatcher

MAKE_LATEST = ("true", "false", "legacy")
_VERSION = re.compile(r"\d+")


@dataclass
class Release:
    id: int
    repo_id: int
    tag_name: str
    target_commitish: str
    name: str | None
    body: str | None
    draft: bool
    prerelease: bool
    author: str
    created_at: str
    updated_at: str
    published_at: str | None = None

    def snapshot(self) -> Release:
        return copy.copy(self)


@dataclass(frozen=True)
class ReleaseChanged(DomainEvent):
    """``action``: created, published, released, prereleased, edited, unpublished, deleted."""

    kind: ClassVar[str] = "release"
    action: str = ""
    release: Any = None
    changes: dict[str, Any] = field(default_factory=dict)

    def webhook_payload(self, hooks: WebhookDispatcher, r: Renderer,
                        repo: RepoMeta) -> tuple[str, str | None, dict[str, Any]]:
        payload: dict[str, Any] = {"action": self.action}
        if self.action == "edited":
            payload["changes"] = self.changes
        payload["release"] = render_release(r, repo, self.release)
        payload.update(hooks._common(r, repo, self.actor))
        return "release", self.action, payload


@dataclass
class _State:
    releases: dict[int, Release] = field(default_factory=dict)
    latest: dict[int, int | None] = field(default_factory=dict)
    ids: itertools.count = field(default_factory=lambda: itertools.count(1))


def _error(status: int, message: str, errors: list[dict[str, Any]] | None = None) -> Exception:
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(status, message, errors)


def _invalid(field_name: str, code: str = "invalid") -> Exception:
    return _error(422, "Validation Failed",
                  [{"resource": "Release", "code": code, "field": field_name}])


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(n) for n in _VERSION.findall(tag))


def render_release(r: Renderer, repo: RepoMeta, rel: Release) -> dict[str, Any]:
    R = r.u.repo_api(repo)
    web = r.u.repo_web(repo)
    from urllib.parse import quote

    tag = quote(rel.tag_name, safe="")
    return {
        "url": f"{R}/releases/{rel.id}",
        "html_url": f"{web}/releases/tag/{tag}",
        "assets_url": f"{R}/releases/{rel.id}/assets",
        "upload_url": (f"{r.u.web}/api/uploads/repos/{repo.owner}/{repo.name}/releases/"
                       f"{rel.id}/assets{{?name,label}}"),
        "tarball_url": None if rel.draft else f"{R}/tarball/{tag}",
        "zipball_url": None if rel.draft else f"{R}/zipball/{tag}",
        "id": rel.id,
        "node_id": legacy_node_id("Release", rel.id),
        "tag_name": rel.tag_name,
        "target_commitish": rel.target_commitish,
        "name": rel.name,
        "body": rel.body,
        "draft": rel.draft,
        "prerelease": rel.prerelease,
        "immutable": False,
        "created_at": rel.created_at,
        "published_at": rel.published_at,
        "updated_at": rel.updated_at,
        "author": r.user_or_ghost(rel.author),
        "assets": [],
    }


class ReleaseService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.state = _State()

    def reset(self) -> None:
        self.state = _State()

    def drop_repo(self, repo: RepoMeta) -> None:
        st = self.state
        st.releases = {k: v for k, v in st.releases.items() if v.repo_id != repo.id}
        st.latest.pop(repo.id, None)

    # ---------------------------------------------------------------------- lookups

    def for_repo(self, repo: RepoMeta, *, drafts: bool) -> list[Release]:
        """Newest first (by id); drafts only for callers with push access."""
        return sorted((r for r in self.state.releases.values()
                       if r.repo_id == repo.id and (drafts or not r.draft)),
                      key=lambda r: -r.id)

    def get(self, repo: RepoMeta, release_id: int) -> Release | None:
        rel = self.state.releases.get(release_id)
        return rel if rel is not None and rel.repo_id == repo.id else None

    def by_tag(self, repo: RepoMeta, tag: str) -> Release | None:
        """The published release of ``tag``."""
        return next((r for r in self.for_repo(repo, drafts=False) if r.tag_name == tag), None)

    def latest(self, repo: RepoMeta) -> Release | None:
        lid = self.state.latest.get(repo.id)
        rel = self.state.releases.get(lid) if lid is not None else None
        if rel is not None and not rel.draft and not rel.prerelease:
            return rel
        return None

    def _legacy_latest(self, repo: RepoMeta) -> int | None:
        full = [r for r in self.for_repo(repo, drafts=False) if not r.prerelease]
        if not full:
            return None
        return max(full, key=lambda r: (r.created_at, version_key(r.tag_name), r.id)).id

    def _apply_latest(self, repo: RepoMeta, rel: Release, make_latest: str) -> None:
        current = self.latest(repo)
        if rel.draft or rel.prerelease:
            if current is None or current.id == rel.id:
                self.state.latest[repo.id] = self._legacy_latest(repo)
            return
        if make_latest == "true":
            self.state.latest[repo.id] = rel.id
        elif make_latest == "legacy" or current is None:
            self.state.latest[repo.id] = self._legacy_latest(repo)

    # ------------------------------------------------------------------------ git

    async def _tag_commit(self, repo: RepoMeta, tag: str) -> str | None:
        git = self.svc.store.git(repo)
        if await git.ref_sha(f"refs/tags/{tag}") is None:
            return None
        return await git.resolve_commit(f"refs/tags/{tag}")

    async def target(self, repo: RepoMeta, tag: str, commitish: str) -> str:
        """The commit the release stands for: its tag's, else ``target_commitish``'s."""
        sha = await self._tag_commit(repo, tag)
        if sha is None:
            git = self.svc.store.git(repo)
            ref = commitish if await git.ref_sha(f"refs/heads/{commitish}") is None else (
                f"refs/heads/{commitish}")
            sha = await git.resolve_commit(ref)
        if sha is None:
            raise _invalid("target_commitish")
        return sha

    async def _commit_date(self, repo: RepoMeta, sha: str) -> str:
        return (await self.svc.store.git(repo).read_commit(sha)).committer.date

    async def _ensure_tag(self, repo: RepoMeta, rel: Release, sha: str, identity: Identity,
                          request_id: str | None) -> None:
        git = self.svc.store.git(repo)
        ref = f"refs/tags/{rel.tag_name}"
        if await git.ref_sha(ref) is not None:
            return
        from mockyard_emulators.ghes.service import ServiceError

        try:
            await self.svc.set_ref(repo, ref, sha, expected_old=None, identity=identity,
                                   request_id=request_id)
        except ServiceError as exc:
            if await git.ref_sha(ref) is None:  # not a concurrent create of the same tag
                raise _invalid("tag_name") from exc

    async def _check_tag(self, repo: RepoMeta, tag: Any, own: Release | None = None) -> str:
        if not isinstance(tag, str) or not tag:
            raise _invalid("tag_name", "missing_field")
        if not await self.svc.store.git(repo).check_ref_format(f"refs/tags/{tag}"):
            raise _invalid("tag_name")
        for other in self.state.releases.values():
            if other.repo_id == repo.id and other.tag_name == tag and other is not own:
                raise _invalid("tag_name", "already_exists")
        return tag

    # ---------------------------------------------------------------------- writes

    async def create(self, repo: RepoMeta, identity: Identity, body: dict[str, Any],
                     request_id: str | None, web: str | None = None) -> Release:
        tag = await self._check_tag(repo, body.get("tag_name"))
        commitish = body.get("target_commitish") or repo.default_branch
        if not isinstance(commitish, str):
            raise _invalid("target_commitish")
        make_latest = self._make_latest(body)
        draft, pre = bool(body.get("draft", False)), bool(body.get("prerelease", False))
        sha = await self.target(repo, tag, commitish)
        name, text = body.get("name"), body.get("body")
        if body.get("generate_release_notes"):
            gen_name, gen_body = await self.notes(repo, tag, sha, None, web)
            name = name if name is not None else gen_name
            text = f"{text}\n\n{gen_body}" if text else gen_body
        now = self.svc.clock()
        rel = Release(next(self.state.ids), repo.id, tag, commitish, name, text, draft, pre,
                      identity.login or "ghost", await self._commit_date(repo, sha), now)
        if not draft:
            await self._ensure_tag(repo, rel, sha, identity, request_id)
            rel.published_at = now
        self.state.releases[rel.id] = rel
        self._apply_latest(repo, rel, make_latest)
        actions = ["created"]
        if not draft:
            actions += ["published", "prereleased" if pre else "released"]
        await self._report(repo, rel, actions, identity, request_id)
        return rel

    @staticmethod
    def _make_latest(body: dict[str, Any]) -> str:
        value = body.get("make_latest", "true")
        if isinstance(value, bool):
            value = "true" if value else "false"
        if value not in MAKE_LATEST:
            raise _invalid("make_latest")
        return value

    async def update(self, repo: RepoMeta, rel: Release, identity: Identity,
                     body: dict[str, Any], request_id: str | None) -> Release:
        changes: dict[str, Any] = {}
        tag = rel.tag_name
        if "tag_name" in body and body["tag_name"] != rel.tag_name:
            tag = await self._check_tag(repo, body["tag_name"], rel)
            changes["tag_name"] = {"from": rel.tag_name}
        commitish = body.get("target_commitish") or rel.target_commitish
        if not isinstance(commitish, str):
            raise _invalid("target_commitish")
        make_latest = self._make_latest(body) if "make_latest" in body else None
        draft = bool(body["draft"]) if "draft" in body else rel.draft
        pre = bool(body["prerelease"]) if "prerelease" in body else rel.prerelease
        sha = await self.target(repo, tag, commitish)
        for key in ("name", "body"):
            if key in body and body[key] != getattr(rel, key):
                changes[key] = {"from": getattr(rel, key) or ""}
        if make_latest is not None and self.latest(repo) is not rel and make_latest == "true":
            changes["make_latest"] = {"to": True}
        was_draft, was_pre = rel.draft, rel.prerelease
        now = self.svc.clock()
        if not draft:
            probe = copy.copy(rel)
            probe.tag_name = tag
            await self._ensure_tag(repo, probe, sha, identity, request_id)
        rel.tag_name, rel.target_commitish = tag, commitish
        rel.name = body.get("name", rel.name)
        rel.body = body.get("body", rel.body)
        rel.draft, rel.prerelease = draft, pre
        rel.created_at = await self._commit_date(repo, sha)
        rel.updated_at = now
        if was_draft and not draft:
            rel.published_at = now
        elif draft:
            rel.published_at = None
        self._apply_latest(repo, rel, make_latest or ("true" if was_draft and not draft
                                                      else "false"))
        actions = []
        if changes:
            actions.append("edited")
        if was_draft and not draft:
            actions += ["published", "prereleased" if pre else "released"]
        elif not was_draft and draft:
            actions.append("unpublished")
        elif not draft and was_pre and not pre:
            actions.append("released")
        elif not draft and not was_pre and pre:
            actions.append("prereleased")
        await self._report(repo, rel, actions or ["updated"], identity, request_id, changes)
        return rel

    async def delete(self, repo: RepoMeta, rel: Release, identity: Identity,
                     request_id: str | None) -> None:
        self.state.releases.pop(rel.id, None)
        if self.state.latest.get(repo.id) == rel.id:
            self.state.latest[repo.id] = self._legacy_latest(repo)
        self.svc.sink.emit(
            "ghes.release.deleted",
            {"repo": repo.full_name, "id": rel.id, "tag": rel.tag_name,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.entity(repo, rel.id), deleted=True, correlation=request_id,
        )
        await self.svc.events.publish(ReleaseChanged(
            RepoRef(repo.id, repo.owner, repo.name), identity, "rest", request_id,
            action="deleted", release=rel.snapshot()))

    # ------------------------------------------------------------------- reporting

    @staticmethod
    def entity(repo: RepoMeta, release_id: int) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "releases", release_id)

    def entity_state(self, repo: RepoMeta, rel: Release) -> dict[str, Any]:
        latest = self.latest(repo)
        return {
            "id": rel.id, "tag_name": rel.tag_name, "name": rel.name, "draft": rel.draft,
            "prerelease": rel.prerelease, "latest": latest is not None and latest.id == rel.id,
            "target_commitish": rel.target_commitish, "author": rel.author,
            "created_at": rel.created_at, "published_at": rel.published_at,
            "updated_at": rel.updated_at, "body": rel.body,
        }

    async def _report(self, repo: RepoMeta, rel: Release, actions: list[str],
                      identity: Identity, request_id: str | None,
                      changes: dict[str, Any] | None = None) -> None:
        self.svc.sink.emit(
            f"ghes.release.{actions[0]}",
            {"repo": repo.full_name, "id": rel.id, "tag": rel.tag_name, "actions": actions,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.entity(repo, rel.id), state=self.entity_state(repo, rel),
            correlation=request_id,
        )
        ref = RepoRef(repo.id, repo.owner, repo.name)
        for action in actions:
            if action == "updated":
                continue
            await self.svc.events.publish(ReleaseChanged(
                ref, identity, "rest", request_id, action=action, release=rel.snapshot(),
                changes=(changes or {}) if action == "edited" else {}))

    # ----------------------------------------------------------------------- notes

    def _previous(self, repo: RepoMeta, tag: str) -> list[Release]:
        return [r for r in self.for_repo(repo, drafts=False) if r.tag_name != tag]

    async def notes(self, repo: RepoMeta, tag: str, target: str, previous_tag: str | None,
                    web: str | None = None) -> tuple[str, str]:
        """``(name, body)`` of generated release notes: the PRs merged between the previous
        release (or ``previous_tag``) and ``target``."""
        git = self.svc.store.git(repo)
        prev_sha = None
        if previous_tag is not None:
            prev_sha = await self._tag_commit(repo, previous_tag)
            if prev_sha is None:
                raise _error(404, "Not Found")
        else:
            for rel in self._previous(repo, tag):
                sha = await self._tag_commit(repo, rel.tag_name)
                if sha is not None and sha != target and await git.is_ancestor(sha, target):
                    previous_tag, prev_sha = rel.tag_name, sha
                    break
        shas = set(await git.rev_list(f"{prev_sha}..{target}" if prev_sha else target))
        merged = sorted((p for p in self.svc.pulls.for_repo(repo)
                         if p.merged and p.merge_commit_sha in shas),
                        key=lambda p: (p.merged_at or "", p.number))
        web = web or self.svc_web(repo)
        lines: list[str] = []
        if merged:
            lines += ["## What's Changed"]
            lines += [f"* {p.title} by @{p.user} in {web}/pull/{p.number}" for p in merged]
            firsts = self._first_contributions(repo, merged)
            if firsts:
                lines += ["", "## New Contributors"]
                lines += [f"* @{p.user} made their first contribution in {web}/pull/{p.number}"
                          for p in firsts]
            lines.append("")
        if previous_tag:
            lines.append(f"**Full Changelog**: {web}/compare/{previous_tag}...{tag}")
        else:
            lines.append(f"**Full Changelog**: {web}/commits/{tag}")
        return tag, "\n".join(lines)

    def _first_contributions(self, repo: RepoMeta,
                             merged: list[PullRequest]) -> list[PullRequest]:
        first: dict[str, PullRequest] = {}
        for p in sorted((p for p in self.svc.pulls.for_repo(repo) if p.merged),
                        key=lambda p: (p.merged_at or "", p.number)):
            first.setdefault(p.user, p)
        return [p for p in merged if first.get(p.user) is p]

    def svc_web(self, repo: RepoMeta) -> str:
        """Web URL of the repository when no request gives one (``external_url`` or the
        hostname)."""
        cfg = self.svc.config
        web = (cfg.external_url or f"http://{cfg.enterprise.hostname}").rstrip("/")
        return f"{web}/{repo.owner}/{repo.name}"
