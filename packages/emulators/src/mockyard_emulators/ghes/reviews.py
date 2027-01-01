"""Pull-request reviews: the minimum branch protection needs.

Create (``APPROVE``, ``REQUEST_CHANGES``, ``COMMENT``, or pending without an event), submit,
list, get, update the body, delete a pending one, dismiss. No review comments (a non-empty
``comments`` list answers 422), no requested reviewers, no code owners. The
``pull_request_review`` webhook is raised for ``submitted`` and ``dismissed``.

Decisions for required reviews (:meth:`ReviewService.decisions`): per user, the latest review
that is ``APPROVED``, ``CHANGES_REQUESTED`` or ``DISMISSED`` (a ``COMMENTED`` review does not
change a decision); only user accounts count (App reviews do not: assumed). With the branch's
``dismiss_stale_reviews``, a push to the head dismisses its approvals.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from mockyard_emulators.ghes.domain import DomainEvent, PullRequestChanged, RepoRef
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.protection import text
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id

if TYPE_CHECKING:
    from mockyard_emulators.ghes.pulls import PullRequest
    from mockyard_emulators.ghes.rest.render import Renderer
    from mockyard_emulators.ghes.service import GhesService
    from mockyard_emulators.ghes.webhooks import WebhookDispatcher

EVENTS = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}


@dataclass
class Review:
    id: int
    repo_id: int
    number: int
    user: str
    body: str
    state: str
    """``PENDING``, ``APPROVED``, ``CHANGES_REQUESTED``, ``COMMENTED`` or ``DISMISSED``."""
    commit_id: str
    created_at: str
    submitted_at: str | None = None
    updated_at: str | None = None
    kind: str = "User"


@dataclass(frozen=True)
class PullRequestReviewChanged(DomainEvent):
    """A review was submitted or dismissed (the ``pull_request_review`` webhook)."""

    kind: ClassVar[str] = "pull_request_review"
    action: str = ""
    review: Any = None
    pull: Any = None

    async def webhook(self, hooks: WebhookDispatcher, r: Renderer,
                      repo: RepoMeta) -> tuple[str, str | None, dict[str, Any]]:
        out = render_review(r, repo, self.review)
        out["state"] = out["state"].lower()
        pr_json = r.pull_request(repo, self.pull, Identity("anonymous"))
        for side in ("head", "base"):
            pr_json[side]["repo"] = hooks.repository(r, repo, False)
        payload = {"action": self.action, "review": out, "pull_request": pr_json}
        payload.update(hooks._common(r, repo, self.actor))
        return "pull_request_review", self.action, payload


def render_review(r: Renderer, repo: RepoMeta, rv: Review) -> dict[str, Any]:
    """``pull-request-review``."""
    R = r.u.repo_api(repo)
    html = f"{r.u.repo_web(repo)}/pull/{rv.number}#pullrequestreview-{rv.id}"
    out: dict[str, Any] = {
        "id": rv.id,
        "node_id": legacy_node_id("PullRequestReview", rv.id),
        "user": r.user_or_ghost(rv.user),
        "body": rv.body,
        "state": rv.state,
        "html_url": html,
        "pull_request_url": f"{R}/pulls/{rv.number}",
        "_links": {"html": {"href": html}, "pull_request": {"href": f"{R}/pulls/{rv.number}"}},
        "commit_id": rv.commit_id,
        "author_association": r.author_association(repo, rv.user),
    }
    if rv.submitted_at is not None:
        out["submitted_at"] = rv.submitted_at
    return out


def _unprocessable(message: str) -> Exception:
    """422 in the ``validation-error-simple`` form (``errors`` are strings)."""
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(422, "Unprocessable Entity", [message])  # type: ignore[list-item]


@dataclass
class _State:
    reviews: dict[int, Review] = field(default_factory=dict)
    ids: itertools.count = field(default_factory=lambda: itertools.count(1))


class ReviewService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.state = _State()

    def reset(self) -> None:
        self.state = _State()

    def drop_repo(self, repo: RepoMeta) -> None:
        self.state.reviews = {k: v for k, v in self.state.reviews.items()
                              if v.repo_id != repo.id}

    def for_pull(self, repo: RepoMeta, pr: PullRequest,
                 viewer: Identity | None = None) -> list[Review]:
        """In order; pending reviews only for their author (as GitHub lists them)."""
        me = (viewer.login or "").lower() if viewer else None
        return [rv for _, rv in sorted(self.state.reviews.items())
                if rv.repo_id == repo.id and rv.number == pr.number
                and (rv.state != "PENDING" or rv.user.lower() == me)]

    def get(self, repo: RepoMeta, pr: PullRequest, review_id: int) -> Review | None:
        rv = self.state.reviews.get(review_id)
        if rv is None or rv.repo_id != repo.id or rv.number != pr.number:
            return None
        return rv

    def decisions(self, repo: RepoMeta, pr: PullRequest) -> tuple[set[str], set[str]]:
        """(users whose latest decision approves, users whose latest requests changes)."""
        latest: dict[str, str] = {}
        for rv in self.for_pull(repo, pr):
            if rv.kind != "User" or rv.state not in ("APPROVED", "CHANGES_REQUESTED",
                                                     "DISMISSED"):
                continue
            latest[rv.user.lower()] = rv.state
        return ({u for u, s in latest.items() if s == "APPROVED"},
                {u for u, s in latest.items() if s == "CHANGES_REQUESTED"})

    # ------------------------------------------------------------------------ changes

    def _check_event(self, pr: PullRequest, identity: Identity, event: str,
                     body: str | None) -> str:
        if event not in EVENTS:
            raise _unprocessable(f"Unknown review event {event!r}")
        if event in ("REQUEST_CHANGES", "COMMENT") and not body:
            raise _unprocessable(f"Body is required for a {event} review")
        if (identity.login or "").lower() == pr.user.lower():
            if event == "APPROVE":
                raise _unprocessable(text("own_approve"))
            if event == "REQUEST_CHANGES":
                raise _unprocessable(text("own_request_changes"))
        return EVENTS[event]

    async def create(self, repo: RepoMeta, pr: PullRequest, identity: Identity, *,
                     body: str | None, event: str | None, commit_id: str | None,
                     request_id: str | None) -> Review:
        login = identity.login or "ghost"
        state = "PENDING" if event is None else self._check_event(pr, identity, event, body)
        if state == "PENDING" and any(rv.state == "PENDING" and rv.user.lower() == login.lower()
                                      for rv in self.for_pull(repo, pr, identity)):
            raise _unprocessable("User can only have one pending review per pull request")
        now = self.svc.clock()
        acct = self.svc.account(login)
        rv = Review(next(self.state.ids), repo.id, pr.number, login, body or "", state,
                    commit_id or pr.head_sha, now,
                    kind=acct.type if acct is not None else "User")
        self.state.reviews[rv.id] = rv
        if state != "PENDING":
            await self._submitted(repo, pr, rv, identity, request_id)
        else:
            self._emit(repo, pr, rv, "review_pending", identity, request_id)
        return rv

    async def submit(self, repo: RepoMeta, pr: PullRequest, rv: Review, identity: Identity, *,
                     event: str, body: str | None, request_id: str | None) -> Review:
        if rv.state != "PENDING":
            raise _unprocessable("Can not submit a non-pending pull request review")
        rv.state = self._check_event(pr, identity, event, body or rv.body)
        if body:
            rv.body = body
        await self._submitted(repo, pr, rv, identity, request_id)
        return rv

    async def _submitted(self, repo: RepoMeta, pr: PullRequest, rv: Review, identity: Identity,
                         request_id: str | None) -> None:
        rv.submitted_at = self.svc.clock()
        self._emit(repo, pr, rv, "reviewed", identity, request_id)
        await self._publish(repo, pr, rv, "submitted", identity, request_id)

    async def dismiss(self, repo: RepoMeta, pr: PullRequest, rv: Review, identity: Identity,
                      *, message: str, request_id: str | None, origin: str = "rest") -> Review:
        if rv.state not in ("APPROVED", "CHANGES_REQUESTED"):
            raise _unprocessable("Can not dismiss a " + rv.state.lower().replace("_", " ")
                                 + " pull request review")
        rv.state = "DISMISSED"
        rv.updated_at = self.svc.clock()
        self._emit(repo, pr, rv, "review_dismissed", identity, request_id, message)
        await self._publish(repo, pr, rv, "dismissed", identity, request_id, origin)
        return rv

    def update_body(self, rv: Review, body: str) -> Review:
        rv.body = body
        rv.updated_at = self.svc.clock()
        return rv

    def delete_pending(self, rv: Review) -> Review:
        if rv.state != "PENDING":
            raise _unprocessable("Can not delete a non-pending pull request review")
        self.state.reviews.pop(rv.id, None)
        return rv

    async def on_pull(self, event: PullRequestChanged) -> None:
        """Domain-event handler: ``dismiss_stale_reviews`` on a push to the head."""
        if event.action != "synchronize":
            return
        repo = self.svc.store.get(event.repo.owner, event.repo.name)
        pr = self.svc.pulls.get(repo, event.number) if repo else None
        if repo is None or pr is None:
            return
        p = self.svc.protection.get(repo, pr.base_ref)
        rules = p.required_pull_request_reviews if p else None
        if rules is None or not rules.dismiss_stale_reviews:
            return
        for rv in self.for_pull(repo, pr):
            if rv.state == "APPROVED":
                await self.dismiss(repo, pr, rv, event.actor, message="Stale review dismissed",
                                   request_id=event.request_id, origin=event.origin)

    # ---------------------------------------------------------------------- reporting

    def _emit(self, repo: RepoMeta, pr: PullRequest, rv: Review, action: str,
              identity: Identity, request_id: str | None, message: str | None = None) -> None:
        details: dict[str, Any] = {"review_id": rv.id, "state": rv.state}
        if message:
            details["message"] = message
        self.svc.pulls._emit(repo, pr, action, identity, request_id, details, timeline=details)

    async def _publish(self, repo: RepoMeta, pr: PullRequest, rv: Review, action: str,
                       identity: Identity, request_id: str | None, origin: str = "rest") -> None:
        await self.svc.events.publish(PullRequestReviewChanged(
            RepoRef(repo.id, repo.owner, repo.name), identity, origin,  # type: ignore[arg-type]
            request_id, action=action, review=Review(**rv.__dict__), pull=pr.snapshot()))

    def summary(self, repo: RepoMeta, pr: PullRequest) -> list[dict[str, Any]]:
        """For the PR state file."""
        return [{"id": rv.id, "user": rv.user, "state": rv.state, "commit_id": rv.commit_id,
                 "submitted_at": rv.submitted_at} for rv in self.for_pull(repo, pr)]
