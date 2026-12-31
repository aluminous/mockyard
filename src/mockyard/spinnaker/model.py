"""Orca-shaped data: statuses, ids, executions, stages and tasks, and Java map ordering.

Shapes follow ``fixtures/spinnaker/1.25.4/reference/run1-final.json`` and the other
``*-final.json`` recordings (Orca 2.19.0). Keys appear in the order Orca serializes them;
absent (null) timestamps are omitted, as Jackson's ``NON_NULL`` does in the recordings.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# ------------------------------------------------------------------------------- statuses

NOT_STARTED = "NOT_STARTED"
RUNNING = "RUNNING"
SUCCEEDED = "SUCCEEDED"
TERMINAL = "TERMINAL"
CANCELED = "CANCELED"
STOPPED = "STOPPED"
SKIPPED = "SKIPPED"
FAILED_CONTINUE = "FAILED_CONTINUE"

COMPLETED = frozenset({SUCCEEDED, TERMINAL, CANCELED, STOPPED, SKIPPED, FAILED_CONTINUE})
"""Statuses after which a stage or task never changes again."""
SUCCESSFUL = frozenset({SUCCEEDED, SKIPPED, FAILED_CONTINUE})
"""Stage statuses that let downstream stages run."""


def now_ms() -> int:
    return int(time.time() * 1000)


def java_bool(value: Any) -> bool:
    """``Boolean.parseBoolean(value.toString())``: only the text ``true`` (any case) is true
    (Orca ``ExecutionLauncher.getBoolean`` for ``limitConcurrent``/``keepWaitingPipelines``;
    absent is false)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).lower() == "true"


# ------------------------------------------------------------------------------------ ids

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ulid_lock = threading.Lock()
_ulid_last: list[int] = [0, 0]


def ulid(ms: int | None = None) -> str:
    """A 26-character ULID (``01M78BTZWKMJKNHHRNNJ44JWDV`` in the recordings), monotonic within
    one millisecond so ids sort like Orca's."""
    with _ulid_lock:
        t = now_ms() if ms is None else ms
        if t == _ulid_last[0]:
            _ulid_last[1] += 1
            rand = _ulid_last[1]
        else:
            rand = int.from_bytes(secrets.token_bytes(10), "big") >> 1
            _ulid_last[:] = [t, rand]
        value = (t << 80) | (rand & ((1 << 80) - 1))
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def new_uuid() -> str:
    """Front50 pipeline ids and Echo event ids are random UUIDs (``f8db5dc7-...``)."""
    return str(uuid.UUID(bytes=os.urandom(16), version=4))


# ---------------------------------------------------------------------- Java map ordering


def java_string_hash(text: str) -> int:
    """``java.lang.String#hashCode`` over UTF-16 code units, as an unsigned 32-bit int."""
    h = 0
    data = text.encode("utf-16-be")
    for i in range(0, len(data), 2):
        h = (31 * h + ((data[i] << 8) | data[i + 1])) & 0xFFFFFFFF
    return h


def java_hash_order(keys: Iterable[str]) -> list[str]:
    """Iteration order of a ``java.util.HashMap`` filled with ``keys`` in this order.

    Orca keeps stage contexts (and every map its expression evaluator rebuilds) in HashMaps,
    so the recorded key order is this one: the reference webhook payload
    ``requester, executionId, manifestRef, application, ...`` comes out of a template whose
    keys were sorted. Buckets are ``(h ^ h >>> 16) & (n - 1)`` with the table doubled past a
    0.75 load factor; within a bucket, insertion order (no treeification below 8 entries).
    """
    items = list(dict.fromkeys(keys))
    n = 16
    while len(items) > n * 0.75:
        n *= 2
    buckets: dict[int, list[str]] = {}
    for key in items:
        h = java_string_hash(key)
        h ^= h >> 16
        buckets.setdefault(h & (n - 1), []).append(key)
    return [k for b in sorted(buckets) for k in buckets[b]]


def jmap(value: Any, *, deep: bool = True) -> Any:
    """Reorder every mapping in ``value`` like a Java HashMap (see :func:`java_hash_order`)."""
    if isinstance(value, Mapping):
        keys = [str(k) for k in value]
        ordered = java_hash_order(keys)
        source = {str(k): v for k, v in value.items()}
        return {k: (jmap(source[k]) if deep else source[k]) for k in ordered}
    if deep and isinstance(value, list):
        return [jmap(v) for v in value]
    return value


# ------------------------------------------------------------------------------ execution


@dataclass
class Task:
    """One Orca task inside a stage (``stage.tasks[]``)."""

    id: str
    name: str
    implementing_class: str
    status: str = NOT_STARTED
    start_time: int | None = None
    end_time: int | None = None
    stage_start: bool = False
    stage_end: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "implementingClass": self.implementing_class,
            "name": self.name,
        }
        if self.start_time is not None:
            out["startTime"] = self.start_time
        if self.end_time is not None:
            out["endTime"] = self.end_time
        out.update({
            "status": self.status,
            "stageStart": self.stage_start,
            "stageEnd": self.stage_end,
            "loopStart": False,
            "loopEnd": False,
        })
        return out


@dataclass
class Stage:
    id: str
    ref_id: str
    type: str
    name: str
    requisite_stage_ref_ids: list[str]
    context: dict[str, Any]
    status: str = NOT_STARTED
    start_time: int | None = None
    end_time: int | None = None
    outputs: dict[str, Any] = field(default_factory=dict)
    tasks: list[Task] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    """The stage as configured (before execution-time evaluation), for the executor."""
    scratch: dict[str, Any] = field(default_factory=dict)
    """Per-run working state of the stage type (never serialized)."""
    parent_stage_id: str | None = None
    """Synthetic stages: the id of the stage that planned them (``parentStageId``)."""
    synthetic_stage_owner: str | None = None
    """``STAGE_BEFORE`` / ``STAGE_AFTER`` for synthetic stages, None for configured ones."""
    last_modified: dict[str, Any] | None = None
    """``lastModified`` set by ``PATCH /pipelines/{id}/stages/{stageId}``."""

    @property
    def synthetic(self) -> bool:
        return self.parent_stage_id is not None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "refId": self.ref_id, "type": self.type,
                               "name": self.name}
        if self.start_time is not None:
            out["startTime"] = self.start_time
        if self.end_time is not None:
            out["endTime"] = self.end_time
        out.update({
            "status": self.status,
            "context": self.context,
            "outputs": self.outputs,
            "tasks": [t.to_json() for t in self.tasks],
        })
        # stages/check-preconditions/*/run-final.json: synthetic stages carry these two
        # between tasks and requisiteStageRefIds; stages/wait/skip-remaining-wait:
        # lastModified comes last.
        if self.synthetic_stage_owner is not None:
            out["syntheticStageOwner"] = self.synthetic_stage_owner
        if self.parent_stage_id is not None:
            out["parentStageId"] = self.parent_stage_id
        out["requisiteStageRefIds"] = list(self.requisite_stage_ref_ids)
        if self.last_modified is not None:
            out["lastModified"] = dict(self.last_modified)
        return out


STAGE_KEYS = ("refId", "type", "name", "requisiteStageRefIds")
"""Stage fields that are lifted out of ``context`` (recordings: never inside ``context``)."""


@dataclass
class Execution:
    id: str
    application: str
    name: str
    stages: list[Stage]
    trigger: dict[str, Any]
    pipeline_config_id: str | None
    build_time: int
    allowed_accounts: list[str]
    status: str = NOT_STARTED
    start_time: int | None = None
    end_time: int | None = None
    canceled: bool = False
    canceled_by: str | None = None
    cancellation_reason: str | None = None
    limit_concurrent: bool = False
    keep_waiting_pipelines: bool = False
    pipeline: dict[str, Any] = field(default_factory=dict)
    """The planned pipeline the stages came from (not serialized)."""
    templated: bool = False
    origin: str | None = "api"
    """``api`` for Gate triggers; executions started by a ``pipeline`` stage have none
    (stages/pipeline/*/child-final.json)."""
    source: dict[str, Any] | None = None
    """``{type: templatedPipeline, version: v2}`` when a planned template was started (v2,
    webhook, ``pipeline`` stage); a direct trigger has none (features/artifact-expressions/)."""
    user: str | None = "anonymous"
    """``authentication.user``: the caller with auth on (``config/spinnaker/auth.yaml``); None
    for an Echo-started (webhook) execution
    (features/triggers/webhook-matching-with-artifacts: ``{allowedAccounts}`` only)."""
    notifications: list[dict[str, Any]] = field(default_factory=list)
    """The config's ``notifications``, copied onto the execution
    (features/triggers/manual-declared-triggers-and-notifications)."""
    waiting_behind: list[str] | None = None
    """While queued by ``limitConcurrent``: the RUNNING executions of the same pipeline
    config it waits for (state projection only, never serialized)."""

    def stage(self, ref_id: str) -> Stage | None:
        return next((s for s in self.stages if s.ref_id == ref_id), None)

    def children(self, parent: Stage, owner: str | None = None) -> list[Stage]:
        """Synthetic stages planned by ``parent`` (in stage-list order)."""
        return [s for s in self.stages if s.parent_stage_id == parent.id
                and (owner is None or s.synthetic_stage_owner == owner)]

    def top_level(self) -> list[Stage]:
        return [s for s in self.stages if s.parent_stage_id is None]

    def stage_by_id(self, stage_id: str) -> Stage | None:
        return next((s for s in self.stages if s.id == stage_id), None)

    def to_json(self, *, expand: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": "PIPELINE",
            "id": self.id,
            "application": self.application,
            "name": self.name,
            "buildTime": self.build_time,
            "canceled": self.canceled,
        }
        if self.canceled_by is not None:
            out["canceledBy"] = self.canceled_by
        if self.cancellation_reason is not None:
            out["cancellationReason"] = self.cancellation_reason
        stages = [s.to_json() for s in self.stages]
        if not expand:
            # gate-api/52-executions-expand-false.json: contexts, outputs, tasks emptied.
            for s in stages:
                s["context"] = {}
                s["outputs"] = {}
                s["tasks"] = []
        out.update({
            "limitConcurrent": self.limit_concurrent,
            "keepWaitingPipelines": self.keep_waiting_pipelines,
            "stages": stages,
        })
        if self.start_time is not None:
            out["startTime"] = self.start_time
        if self.end_time is not None:
            out["endTime"] = self.end_time
        out.update({
            "status": self.status,
            "authentication": ({"user": self.user} if self.user else {})
            | {"allowedAccounts": list(self.allowed_accounts)},
        })
        if self.origin is not None:
            out["origin"] = self.origin
        trigger = self.trigger_json()
        if not expand and "parentExecution" in trigger:
            # stages/pipeline/child-success-wait/04-executions-list.json
            trigger["parentExecution"] = {**trigger["parentExecution"], "stages": []}
        out["trigger"] = trigger
        if self.pipeline_config_id is not None:
            out["pipelineConfigId"] = self.pipeline_config_id
        if self.source is not None:
            out["source"] = dict(self.source)
        out.update({"notifications": [jmap(n) for n in self.notifications],
                    "initialConfig": {}, "systemNotifications": []})
        return out

    def trigger_json(self) -> dict[str, Any]:
        """The trigger as stored: parameters in Java HashMap order (recorded), while
        expressions see them in request order (``trigger`` keeps that)."""
        out = dict(self.trigger)
        for key, value in out.items():
            if isinstance(value, Mapping):
                out[key] = jmap(value)
        return out

    def summary(self) -> dict[str, Any]:
        """The reader-friendly head of the execution's state entity."""
        errors = []
        for s in self.stages:
            exc = s.context.get("exception")
            if s.status in (TERMINAL, STOPPED, FAILED_CONTINUE) and isinstance(exc, Mapping):
                details = exc.get("details") or {}
                msgs = details.get("errors") or ([details["error"]] if details.get("error")
                                                 else [])
                errors.append({"stage": s.name, "errors": [str(m)[:500] for m in msgs]})
            hook = s.context.get("webhook")
            if s.status in (TERMINAL, STOPPED, FAILED_CONTINUE) and isinstance(hook, Mapping) \
                    and hook.get("error") and not exc:
                errors.append({"stage": s.name, "errors": [str(hook["error"])[:500]]})
            for kato in s.context.get("kato.tasks") or []:
                if isinstance(kato, Mapping) and kato.get("exception"):
                    errors.append({"stage": s.name,
                                   "errors": [str(kato["exception"].get("message"))[:500]]})
        return {
            "application": self.application,
            "pipeline": self.name,
            "status": self.status,
            "canceled": self.canceled,
            "started": self.start_time,
            "ended": self.end_time,
            "trigger": {"type": self.trigger.get("type"), "user": self.trigger.get("user"),
                        "parameters": self.trigger.get("parameters")},
            "stages": [
                {"refId": s.ref_id, "name": s.name, "type": s.type, "status": s.status,
                 "tasks": " ".join(f"{t.name}:{t.status}" for t in s.tasks)}
                for s in self.stages
            ],
            "errors": errors,
            # A manualJudgment waiting for an answer (PATCH /pipelines/{id}/stages/{stageId}):
            # what someone watching the state folder needs to answer it.
            "waitingForJudgment": [
                {"stage": s.name, "refId": s.ref_id, "stageId": s.id,
                 "instructions": s.context.get("instructions"),
                 "judgmentInputs": [i.get("value") if isinstance(i, Mapping) else i
                                    for i in s.context.get("judgmentInputs") or []],
                 "answer": f"PATCH /pipelines/{self.id}/stages/{s.id} "
                           '{"judgmentStatus": "continue"|"stop", "judgmentInput": ...}'}
                for s in self.stages if s.type == "manualJudgment" and s.status == RUNNING],
            # limitConcurrent: queued behind a RUNNING execution of the same config.
            **({"waiting": {
                "reason": "limitConcurrent: another execution of this pipeline is running",
                "behind": list(self.waiting_behind),
                "keepWaitingPipelines": self.keep_waiting_pipelines}}
               if self.waiting_behind is not None and self.status == NOT_STARTED else {}),
        }


def allowed_accounts_order(accounts: Iterable[str]) -> list[str]:
    """``authentication.allowedAccounts``: recorded as ``["target-b", "target-a"]`` for accounts
    ``target-a``/``target-b`` (a Java set's order); reproduced as reverse-sorted."""
    return sorted(set(accounts), reverse=True)
