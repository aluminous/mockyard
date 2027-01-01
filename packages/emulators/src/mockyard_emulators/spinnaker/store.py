"""In-memory Front50/Orca state, reported through an :class:`EventSink` as entities.

Entities (``docs/spinnaker.md``, "State files"):

* ``spinnaker/applications/<app>``
* ``spinnaker/templates/<id>``
* ``spinnaker/applications/<app>/pipelines/<name>``
* ``spinnaker/executions/<id>`` (summary first, then ``execution``: the full Orca JSON)
* ``spinnaker/tasks/<id>`` (application/template orchestrations as Gate shows them)
* ``spinnaker/applied/<account>/<namespace>/<kind>/<name>`` (the applied-objects ledger)
* ``spinnaker/unimplemented/<n>``, ``spinnaker/echo/<n>-<type>``
"""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from mockyard_emulators.core import EventSink, entity_path
from mockyard_emulators.spinnaker.model import COMPLETED, Execution, now_ms


@dataclass
class TemplateRecord:
    id: str
    latest: dict[str, Any]
    tags: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class AppliedRecord:
    account: str
    namespace: str
    kind: str
    name: str
    api_version: str
    execution_id: str | None
    stage: str | None
    applied_at: int
    created_namespace: bool = False
    """The emulator created this namespace (reset deletes only those)."""

    def key(self) -> tuple[str, str, str, str]:
        return (self.account, self.namespace or "_cluster", self.kind, self.name)

    def to_json(self) -> dict[str, Any]:
        return {"account": self.account, "namespace": self.namespace, "kind": self.kind,
                "name": self.name, "apiVersion": self.api_version,
                "execution": self.execution_id, "stage": self.stage,
                "appliedAt": self.applied_at, "createdNamespace": self.created_namespace}


class SpinnakerStore:
    def __init__(self, sink: EventSink) -> None:
        self.sink = sink
        self.lock = threading.RLock()
        self.applications: dict[str, dict[str, Any]] = {}
        self.templates: dict[str, TemplateRecord] = {}
        self.pipelines: dict[str, dict[str, Any]] = {}
        self.visible_at: dict[str, float] = {}
        """Pipeline id -> loop time from which reads see it (visibility-timing.json)."""
        self.executions: dict[str, Execution] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.applied: dict[tuple[str, str, str, str], AppliedRecord] = {}
        self.unimplemented: dict[str, int] = {}
        self.unimplemented_counts: dict[int, int] = {}
        self.echo_seq = 0
        self._dirty: set[str] = set()
        self._statuses: dict[str, dict[str, Any]] = {}
        """Execution id -> its last ``spinnaker.execution.status`` event."""
        self._flush_handle: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.coalesce = 0.02
        self.generation = 0
        """Bumped by :meth:`clear` (a reset): a request that waited across it drops its
        write (it belongs to the old epoch)."""

    # ------------------------------------------------------------------ applications

    def put_application(self, name: str, attributes: dict[str, Any], *,
                        kind: str = "spinnaker.application.saved") -> None:
        with self.lock:
            self.applications[name] = attributes
        self.sink.emit(kind, {"application": name},
                       entity=entity_path("spinnaker", "applications", name),
                       state={"name": name, "attributes": attributes})

    # -------------------------------------------------------------------- templates

    def put_template(self, template: dict[str, Any], *, tag: str | None = None,
                     kind: str = "spinnaker.template.saved") -> None:
        tid = str(template["id"])
        with self.lock:
            rec = self.templates.get(tid)
            if rec is None:
                rec = self.templates[tid] = TemplateRecord(tid, template)
            if tag:
                rec.tags[tag] = template
            else:
                rec.latest = template
        self._emit_template(tid, kind)

    def delete_template(self, tid: str) -> None:
        with self.lock:
            self.templates.pop(tid, None)
        self.sink.emit("spinnaker.template.deleted", {"id": tid},
                       entity=entity_path("spinnaker", "templates", tid), deleted=True)

    def _emit_template(self, tid: str, kind: str) -> None:
        rec = self.templates[tid]
        state = {"id": tid, "name": (rec.latest.get("metadata") or {}).get("name"),
                 "tags": sorted(rec.tags), "template": rec.latest}
        if rec.tags:
            state["tagged"] = rec.tags
        self.sink.emit(kind, {"id": tid}, entity=entity_path("spinnaker", "templates", tid),
                       state=state)

    def template(self, tid: str, tag: str | None = None) -> dict[str, Any] | None:
        with self.lock:
            rec = self.templates.get(tid)
            if rec is None:
                return None
            if tag:
                return rec.tags.get(tag)
            return rec.latest

    # -------------------------------------------------------------------- pipelines

    def put_pipeline(self, config: dict[str, Any], *, visible_at: float = 0.0) -> None:
        pid = str(config["id"])
        with self.lock:
            self.pipelines[pid] = config
            self.visible_at[pid] = visible_at
        self.sink.emit("spinnaker.pipeline.saved",
                       {"application": config.get("application"), "name": config.get("name"),
                        "id": pid},
                       entity=entity_path("spinnaker", "applications",
                                          str(config.get("application")), "pipelines",
                                          str(config.get("name"))),
                       state=config)

    def delete_pipeline(self, pid: str) -> None:
        with self.lock:
            config = self.pipelines.pop(pid, None)
            self.visible_at.pop(pid, None)
        if config is not None:
            self.sink.emit("spinnaker.pipeline.deleted",
                           {"application": config.get("application"),
                            "name": config.get("name"), "id": pid},
                           entity=entity_path("spinnaker", "applications",
                                              str(config.get("application")), "pipelines",
                                              str(config.get("name"))),
                           deleted=True)

    def pipelines_of(self, app: str, *, now: float | None = None) -> list[dict[str, Any]]:
        with self.lock:
            out = [p for pid, p in self.pipelines.items()
                   if p.get("application") == app
                   and (now is None or self.visible_at.get(pid, 0.0) <= now)]
        return out

    def pipelines_of_all(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Every visible config (Echo's pipeline cache, for trigger matching)."""
        with self.lock:
            return [p for pid, p in self.pipelines.items()
                    if now is None or self.visible_at.get(pid, 0.0) <= now]

    def find_pipeline(self, app: str, name_or_id: str, *, now: float | None = None,
                      by_id: bool = True) -> dict[str, Any] | None:
        for p in self.pipelines_of(app, now=now):
            if p.get("name") == name_or_id or (by_id and p.get("id") == name_or_id):
                return p
        return None

    # ------------------------------------------------------------------- executions

    def add_execution(self, execution: Execution) -> None:
        with self.lock:
            self.executions[execution.id] = execution
        self._emit_execution(execution, "spinnaker.execution.created")
        self._emit_status(execution)

    def execution_changed(self, execution: Execution, *, now: bool = False) -> None:
        """Report the execution's state; coalesced (20 ms) unless ``now`` or finished. Every
        change of a status is an event of its own, at once."""
        self._emit_status(execution)
        if now or execution.status in COMPLETED or self._loop is None:
            self._dirty.discard(execution.id)
            self._emit_execution(execution, "spinnaker.execution.updated")
            return
        self._dirty.add(execution.id)
        if self._flush_handle is None:
            self._flush_handle = self._loop.call_later(self.coalesce, self._flush)

    def _emit_status(self, execution: Execution) -> None:
        stages = [{"refId": s.ref_id, "status": s.status,
                   "tasks": [[t.name, t.status] for t in s.tasks]} for s in execution.stages]
        state = {"status": execution.status, "stages": stages}
        if self._statuses.get(execution.id) != state:
            self._statuses[execution.id] = state
            self.sink.emit("spinnaker.execution.status", {"id": execution.id, **state},
                           correlation=execution.id)

    def _flush(self) -> None:
        self._flush_handle = None
        dirty, self._dirty = self._dirty, set()
        for eid in sorted(dirty):
            ex = self.executions.get(eid)
            if ex is not None:
                self._emit_execution(ex, "spinnaker.execution.updated")

    def flush_executions(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
        self._flush()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _emit_execution(self, execution: Execution, kind: str) -> None:
        with self.lock:
            body = execution.to_json()
            state = dict(execution.summary())
            state["execution"] = copy.deepcopy(body)
        self.sink.emit(kind, {"id": execution.id, "application": execution.application,
                              "pipeline": execution.name, "status": execution.status},
                       entity=entity_path("spinnaker", "executions", execution.id),
                       state=state, correlation=execution.id)

    def executions_of(self, app: str) -> list[Execution]:
        with self.lock:
            return [e for e in self.executions.values() if e.application == app]

    # ------------------------------------------------------------------------ tasks

    def put_task(self, task: dict[str, Any]) -> None:
        tid = str(task["id"])
        with self.lock:
            self.tasks[tid] = task
        self.sink.emit("spinnaker.task.updated",
                       {"id": tid, "name": task.get("name"), "status": task.get("status")},
                       entity=entity_path("spinnaker", "tasks", tid), state=task,
                       correlation=tid)

    # --------------------------------------------------------------------- ledger

    def record_applied(self, rec: AppliedRecord, manifest: dict[str, Any]) -> None:
        with self.lock:
            old = self.applied.get(rec.key())
            if old is not None and old.created_namespace:
                rec.created_namespace = True
            self.applied[rec.key()] = rec
        state = rec.to_json()
        state["manifest"] = manifest
        self.sink.emit("spinnaker.applied", {k: v for k, v in rec.to_json().items()
                                             if k in ("account", "namespace", "kind", "name",
                                                      "execution", "stage")},
                       entity=self.applied_entity(rec), state=state,
                       correlation=rec.execution_id)

    def forget_applied(self, rec: AppliedRecord) -> None:
        with self.lock:
            self.applied.pop(rec.key(), None)
        self.sink.emit("spinnaker.applied.deleted",
                       {"account": rec.account, "namespace": rec.namespace, "kind": rec.kind,
                        "name": rec.name}, entity=self.applied_entity(rec), deleted=True)

    @staticmethod
    def applied_entity(rec: AppliedRecord) -> str:
        return entity_path("spinnaker", "applied", rec.account, rec.namespace or "_cluster",
                           rec.kind, rec.name)

    def applied_records(self, account: str | None = None) -> Iterator[AppliedRecord]:
        with self.lock:
            records = list(self.applied.values())
        for r in records:
            if account is None or r.account == account:
                yield r

    # -------------------------------------------------------------- unimplemented

    def record_unimplemented(self, method: str, path: str) -> int:
        key = f"{method} {path}"
        with self.lock:
            if key not in self.unimplemented:
                self.unimplemented[key] = len(self.unimplemented) + 1
            n = self.unimplemented[key]
            self.unimplemented_counts[n] = self.unimplemented_counts.get(n, 0) + 1
            count = self.unimplemented_counts[n]
        self.sink.emit("spinnaker.api.unimplemented", {"method": method, "path": path},
                       entity=entity_path("spinnaker", "unimplemented", n),
                       state={"n": n, "count": count, "method": method, "path": path,
                              "last": now_ms()})
        return n

    # ---------------------------------------------------------------------- echo

    def next_echo(self) -> int:
        with self.lock:
            self.echo_seq += 1
            return self.echo_seq

    # --------------------------------------------------------------------- reset

    def clear(self) -> None:
        with self.lock:
            self.generation += 1
            self.applications.clear()
            self.templates.clear()
            self.pipelines.clear()
            self.visible_at.clear()
            self.executions.clear()
            self.tasks.clear()
            self.unimplemented.clear()
            self.unimplemented_counts.clear()
            self.echo_seq = 0
            self._dirty.clear()
            self._statuses.clear()
