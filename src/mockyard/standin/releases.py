"""The release model: a state machine with per-cluster sub-state and a timeline.

    received -> pipeline_ready -> triggered -> webhook_stage_called -> deploying -> rolled_out
         \\____________\\______________\\_______________\\________________\\-> failed

States only move forward (events can arrive out of order: a webhook-stage call can beat the
trigger's answer, an Echo ``complete`` can beat its ``starting``); ``rolled_out`` and
``failed`` are final.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

STATES = ("received", "pipeline_ready", "triggered", "webhook_stage_called", "deploying",
          "rolled_out", "failed")
RANK = {name: i for i, name in enumerate(STATES[:-2])}
FINAL = frozenset({"rolled_out", "failed"})
EXECUTION_RANK = {"NOT_STARTED": 0, "BUFFERED": 0, "RUNNING": 1, "PAUSED": 1, "SUSPENDED": 1}
"""Statuses not listed (SUCCEEDED, TERMINAL, CANCELED, STOPPED, ...) are terminal: rank 2."""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def execution_rank(status: str | None) -> int:
    if status is None:
        return -1
    return EXECUTION_RANK.get(status, 2)


@dataclass
class ClusterState:
    account: str
    context: str
    cluster: str
    namespace: str
    status: str = "pending"
    """pending | progressing | healthy | degraded | aborted | error"""
    phase: str | None = None
    current_step: int | None = None
    stable_hash: str | None = None
    canary_hash: str | None = None
    rollouts: dict[str, dict[str, Any]] = field(default_factory=dict)
    notifications: list[dict[str, Any]] = field(default_factory=list)
    steps_completed: list[str] = field(default_factory=list)
    notified_completed: bool = False
    notified_aborted: bool = False
    error: str | None = None
    checked_at: str | None = None
    last_snapshot: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = dict(vars(self))
        out.pop("last_snapshot")
        return out


@dataclass
class Release:
    id: str
    repo: str
    sha: str
    source: str
    """``pull_request`` or ``push``."""
    created: float
    pr: int | None = None
    delivery: str | None = None
    installation: int | None = None
    default_branch: str | None = None
    state: str = "received"
    reason: str | None = None
    finished: float | None = None
    pipeline: dict[str, Any] = field(default_factory=dict)
    execution: dict[str, Any] = field(default_factory=lambda: {
        "id": None, "status": None, "stages": {}})
    webhook_stage: dict[str, Any] = field(default_factory=lambda: {"called": 0})
    clusters: dict[str, ClusterState] = field(default_factory=dict)
    comment: dict[str, Any] | None = None
    timeline: list[dict[str, Any]] = field(default_factory=list)
    github: dict[str, Any] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)
    updated: float = 0.0
    created_mono: float = 0.0

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def name(self) -> str:
        return self.repo.split("/", 1)[1]

    @property
    def final(self) -> bool:
        return self.state in FINAL

    def add(self, now: float, kind: str, **data: Any) -> dict[str, Any]:
        entry = {"at": iso(now), "kind": kind, **data}
        self.timeline.append(entry)
        self.updated = now
        return entry

    def advance(self, now: float, state: str, why: str) -> bool:
        if self.final or RANK[state] <= RANK[self.state]:
            return False
        previous = self.state
        self.state = state
        self.add(now, "state", **{"from": previous, "to": state, "why": why})
        return True

    def finish(self, now: float, state: str, reason: str | None = None) -> bool:
        if self.final:
            return False
        previous = self.state
        self.state = state
        self.reason = reason
        self.finished = now
        self.add(now, "state", **{"from": previous, "to": state,
                                   "why": reason or "every target healthy"})
        return True

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "repo": self.repo,
            "sha": self.sha,
            "pr": self.pr,
            "source": self.source,
            "reason": self.reason,
            "execution_id": self.execution.get("id"),
            "clusters": {name: c.status for name, c in self.clusters.items()},
            "created_at": iso(self.created),
            "finished_at": iso(self.finished) if self.finished else None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "delivery": self.delivery,
            "installation": self.installation,
            "default_branch": self.default_branch,
            "github": self.github,
            "pipeline": self.pipeline,
            "execution": self.execution,
            "webhook_stage": self.webhook_stage,
            "clusters": {name: c.to_dict() for name, c in self.clusters.items()},
            "comment": self.comment,
            "updated_at": iso(self.updated) if self.updated else None,
            "timeline": self.timeline,
        }
