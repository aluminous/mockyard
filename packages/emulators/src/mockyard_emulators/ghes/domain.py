"""Internal domain events: what happened to repositories, independent of the journal.

The journal events (``ghes.*``) are for people and tests; these typed events are for other
parts of the emulator. M5b's webhook layer subscribes here and turns ``Push`` into ``push``
deliveries, ``RefCreated``/``RefDeleted`` into ``create``/``delete``, and so on.

Ordering guarantee: for one repository, events are published in the order the changes were
applied. For a git push touching several refs, per ref: ``RefCreated`` or ``RefDeleted`` first
(if applicable), then ``Push``. Events published by handlers (``synchronize`` and
``CheckSuiteChanged(requested)`` caused by a push) are delivered after the event that caused
them has reached every handler.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from mockyard_emulators.ghes.identity import Identity

log = logging.getLogger(__name__)

Origin = Literal["git", "rest", "seed", "admin"]


@dataclass(frozen=True)
class RepoRef:
    id: int
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class PersonInfo:
    name: str
    email: str
    date: str


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    tree: str
    message: str
    author: PersonInfo
    committer: PersonInfo
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()


@dataclass(frozen=True)
class DomainEvent:
    kind: ClassVar[str] = "event"
    repo: RepoRef
    actor: Identity
    origin: Origin
    request_id: str | None


@dataclass(frozen=True)
class Push(DomainEvent):
    """One ref changed. ``before``/``after`` are exact SHAs (40 zeros when absent)."""

    kind: ClassVar[str] = "push"
    ref: str = ""
    before: str = ""
    after: str = ""
    created: bool = False
    deleted: bool = False
    forced: bool = False
    commits: tuple[CommitInfo, ...] = ()
    """New commits (oldest first): reachable from ``after`` but from no ref before the push."""
    commits_truncated: bool = False
    head_commit: CommitInfo | None = None


@dataclass(frozen=True)
class RefCreated(DomainEvent):
    kind: ClassVar[str] = "ref.created"
    ref: str = ""
    sha: str = ""


@dataclass(frozen=True)
class RefDeleted(DomainEvent):
    kind: ClassVar[str] = "ref.deleted"
    ref: str = ""
    sha: str = ""


@dataclass(frozen=True)
class RepositoryCreated(DomainEvent):
    kind: ClassVar[str] = "repository.created"


@dataclass(frozen=True)
class RepositoryDeleted(DomainEvent):
    kind: ClassVar[str] = "repository.deleted"


@dataclass(frozen=True)
class RepositoryUpdated(DomainEvent):
    kind: ClassVar[str] = "repository.updated"
    changes: dict[str, Any] = field(default_factory=dict)


Handler = Callable[[DomainEvent], Awaitable[None] | None]


class DomainEventBus:
    """In-process publish/subscribe. Handlers run in subscription order; a failing handler is
    logged and counted, never propagated to the publisher (a broken webhook must not fail a
    push)."""

    def __init__(self) -> None:
        self._subs: list[tuple[frozenset[str] | None, Handler]] = []
        self.failures = 0

    def subscribe(self, handler: Handler, kinds: list[str] | None = None) -> Callable[[], None]:
        """Subscribe to all events, or only ``kinds`` (``push``, ``ref.created``, ...).
        Returns an unsubscribe function."""
        entry = (frozenset(kinds) if kinds else None, handler)
        self._subs.append(entry)

        def unsubscribe() -> None:
            if entry in self._subs:
                self._subs.remove(entry)

        return unsubscribe

    async def publish(self, event: DomainEvent) -> None:
        """Deliver ``event`` to every handler. An event published *by a handler* (a push
        causing ``synchronize`` or a check suite) is queued and delivered after the current
        event has reached all handlers, so every subscriber sees causes before effects. The
        outermost ``publish`` returns once the whole cascade is delivered."""
        queue = _PENDING.get()
        if queue is not None:
            queue.append(event)
            return
        queue = [event]
        token = _PENDING.set(queue)
        try:
            while queue:
                await self._deliver(queue.pop(0))
        finally:
            _PENDING.reset(token)

    async def _deliver(self, event: DomainEvent) -> None:
        for kinds, handler in list(self._subs):
            if kinds is not None and event.kind not in kinds:
                continue
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                self.failures += 1
                log.exception("domain event handler failed for %s", event.kind)


_PENDING: ContextVar[list[DomainEvent] | None] = ContextVar("ghes_domain_pending", default=None)


@dataclass(frozen=True)
class PullRequestChanged(DomainEvent):
    """``action``: opened, edited, closed, reopened, synchronize. ``pull`` is a snapshot
    (``mockyard_emulators.ghes.pulls.PullRequest``) taken when the change was applied."""

    kind: ClassVar[str] = "pull_request"
    action: str = ""
    number: int = 0
    pull: Any = None
    changes: dict[str, Any] = field(default_factory=dict)
    before: str | None = None
    after: str | None = None


@dataclass(frozen=True)
class IssueCommentChanged(DomainEvent):
    """``action``: created, edited, deleted. ``comment``/``pull`` are snapshots."""

    kind: ClassVar[str] = "issue_comment"
    action: str = ""
    number: int = 0
    comment: Any = None
    pull: Any = None
    changes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckSuiteChanged(DomainEvent):
    """``action``: requested (push), rerequested, completed. ``suite`` is a snapshot."""

    kind: ClassVar[str] = "check_suite"
    action: str = ""
    suite: Any = None


@dataclass(frozen=True)
class CheckRunChanged(DomainEvent):
    """``action``: created, completed, rerequested, requested_action."""

    kind: ClassVar[str] = "check_run"
    action: str = ""
    run: Any = None
    suite: Any = None
    requested_action: str | None = None


@dataclass(frozen=True)
class StatusCreated(DomainEvent):
    kind: ClassVar[str] = "status"
    status: Any = None
