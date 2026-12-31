"""Asynchronous DAG execution with Orca's status semantics.

Recorded behaviour this module reproduces (``FIDELITY.md`` has one row per point):

* creation: the execution exists with every stage ``NOT_STARTED``; the whole stage list is
  evaluated once against the trigger (``execution`` is null then, so ``${execution.id}``
  stays) with a private copy of the parameters, so an assignment
  ``${parameters.x = 'changed'}`` is seen by the later stages' pre-pass only
  (``reference/run1-snapshots/001``, ``expressions/corpus-final.json``);
* each stage is evaluated again when it starts (summary + ``exception`` with
  ``Failed Expression Evaluation``) and after each task;
* ``stageEnabled`` false -> ``SKIPPED`` without ``startTime``;
* failures (Orca ``failureStatus``): ``continuePipeline`` -> ``FAILED_CONTINUE``, downstream
  runs; else ``failPipeline`` absent or true -> stage and execution ``TERMINAL`` at once,
  running siblings ``CANCELED`` shortly after; ``failPipeline: false`` -> ``STOPPED``,
  downstream not run; a ``STOPPED`` stage (synthetic ones included) with
  ``completeOtherBranchesThenFail`` makes the execution ``TERMINAL`` once the other
  branches finished; ``failOnFailedExpressions`` with a non-empty summary -> stage
  ``TERMINAL``;
* synthetic stages (``StageType.before_stages``, stages/check-preconditions): planned when
  the parent starts, inserted before it in the stage list with refId ``<parent><n``,
  ``parentStageId`` and ``syntheticStageOwner``; they run in parallel and never fail the
  execution themselves: the parent completes after them with Orca's
  ``determineStatus`` over their statuses (``TERMINAL`` -> the parent's own failure
  status, then ``STOPPED``, ``CANCELED``, ``FAILED_CONTINUE``, all ``SUCCEEDED``);
* cancel: ``canceled``/``canceledBy``/``cancellationReason``, ``orca:pipeline:failed`` at
  once, interruptible stages ``CANCELED`` (task too), execution ``CANCELED`` and a second
  ``orca:pipeline:failed``; a stage blocked in a synchronous call stays ``RUNNING``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import itertools
import logging
from collections.abc import Awaitable, Coroutine, Mapping
from typing import Any, Protocol

from mockyard.spinnaker.expressions import (
    Evaluated,
    Expressions,
    ExpressionsUnavailable,
    off_loop,
    reaches_url,
)
from mockyard.spinnaker.model import (
    CANCELED,
    COMPLETED,
    FAILED_CONTINUE,
    NOT_STARTED,
    RUNNING,
    SKIPPED,
    STOPPED,
    SUCCEEDED,
    SUCCESSFUL,
    TERMINAL,
    Execution,
    Stage,
    Task,
    jmap,
    now_ms,
    ulid,
)
from mockyard.spinnaker.stages import (
    Canceled,
    StageRegistry,
    StageRun,
    TaskResult,
    TimedOut,
)
from mockyard.spinnaker.store import SpinnakerStore
from mockyard.spinnaker.timing import Timing

log = logging.getLogger(__name__)

FAILED_TASK = frozenset({TERMINAL, CANCELED, FAILED_CONTINUE})
NO_EVAL_KEYS = frozenset({"expressionEvaluationSummary", "exception"})
PURGED_REASON = ("This execution was queued but then canceled because a newer queued execution "
                 "superceded it. This pipeline is configured to automatically cancel waiting "
                 "executions.")
"""``StartWaitingExecutionsHandler`` (orca-queue 2.19.0), spelling included."""


class Listener(Protocol):
    def on_event(self, kind: str, execution: Execution, stage: Stage | None = None,
                 task: Task | None = None) -> None: ...


class _NoListener:
    def on_event(self, kind: str, execution: Execution, stage: Stage | None = None,
                 task: Task | None = None) -> None:
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def _skip(path: tuple, value: Any) -> bool:
    return bool(path) and path[0] in NO_EVAL_KEYS


class _ExecutionRun:
    def __init__(self, execution: Execution) -> None:
        self.execution = execution
        self.stage_runs: dict[str, StageRun] = {}
        self.stage_tasks: dict[str, asyncio.Task[None]] = {}
        self.spawned: set[asyncio.Task[Any]] = set()
        self.halted = False
        self.fail_at_end = False
        self.main: asyncio.Task[None] | None = None
        self.silent: set[str] = set()
        self.abandoned: set[str] = set()
        """Stages a cancel could not interrupt (blocked in a synchronous call): they stay
        RUNNING when the call returns after the execution ended."""
        self.done = asyncio.Event()
        self.waiting: asyncio.Future[str] | None = None
        """Set while queued by ``limitConcurrent`` (Orca's pending execution queue): resolved
        with ``start`` (handle StartExecution again) or ``drop`` (purged)."""
        self.released = False
        """``StartWaitingExecutions`` was sent for this execution's completion."""
        self.pushed = 0
        """Order of this execution's latest ``StartExecution`` message (Orca's queue hands
        them out in that order)."""
        self.starting = False
        """Handed back by ``StartWaitingExecutions``; its ``StartExecution`` not handled yet."""


class Executor:
    def __init__(self, store: SpinnakerStore, registry: StageRegistry, timing: Timing,
                 expressions: Expressions, services: Any,
                 listener: Listener | None = None) -> None:
        self.store = store
        self.registry = registry
        self.timing = timing
        self.expressions = expressions
        self.services = services
        self.listener: Listener = listener or _NoListener()
        self.runs: dict[str, _ExecutionRun] = {}
        self.pending: dict[str, list[_ExecutionRun]] = {}
        """Orca's ``PendingExecutionService``: queued executions per pipeline config id,
        oldest first."""
        self._pushes = itertools.count(1)

    # ------------------------------------------------------------------ plumbing

    def changed(self, execution: Execution, *, now: bool = False) -> None:
        self.store.execution_changed(execution, now=now)

    def emit(self, kind: str, execution: Execution, stage: Stage | None = None,
             task: Task | None = None) -> None:
        try:
            self.listener.on_event(kind, execution, stage, task)
        except Exception:  # noqa: BLE001 - a listener must never break an execution
            log.exception("event listener failed for %s", kind)

    def spawn(self, execution: Execution, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        run = self.runs.get(execution.id)
        if run is not None:
            run.spawned.add(task)
            task.add_done_callback(run.spawned.discard)
        return task

    # ------------------------------------------------------------- expressions

    def root_variables(self, execution: Execution, stage: Stage) -> Mapping[str, Any]:
        """Orca's root for ``stage`` (the evaluator builds it: context keys, ``execution``,
        ``trigger``, ``parameters``, ancestors' outputs); parameters are a fresh copy, so the
        stored trigger never changes."""
        body = execution.to_json()
        body["trigger"] = copy.deepcopy(execution.trigger)  # maps in request order
        params = copy.deepcopy(execution.trigger.get("parameters") or {})
        return self.expressions.stage_variables(body, stage.to_json(), parameters=params)

    @staticmethod
    def ancestors(execution: Execution, stage: Stage) -> list[Stage]:
        """Upstream stages, nearest first (breadth-first over requisiteStageRefIds)."""
        out: list[Stage] = []
        seen: set[str] = set()
        queue = list(stage.requisite_stage_ref_ids)
        while queue:
            ref = queue.pop(0)
            if ref in seen:
                continue
            seen.add(ref)
            parent = execution.stage(ref)
            if parent is not None:
                out.append(parent)
                queue += parent.requisite_stage_ref_ids
        return out

    def evaluate_for_stage(self, execution: Execution, stage: Stage, obj: Any) -> Evaluated:
        root = self.root_variables(execution, stage)
        return self.expressions.evaluate(obj, root, execution=execution.to_json(),
                                         stage=stage.to_json(), skip=_skip)

    def _root_copy(self, execution: Execution, stage: Stage) -> Mapping[str, Any]:
        """:meth:`root_variables` over deep copies (for a pass in a worker thread: it never
        shares a map with the loop)."""
        body = copy.deepcopy(execution.to_json())
        body["trigger"] = copy.deepcopy(execution.trigger)
        params = copy.deepcopy(execution.trigger.get("parameters") or {})
        return self.expressions.stage_variables(body, copy.deepcopy(stage.to_json()),
                                                parameters=params)

    async def evaluate_for_stage_async(self, execution: Execution, stage: Stage,
                                       obj: Any) -> Evaluated:
        """:meth:`evaluate_for_stage`, in a worker thread when ``obj`` can reach a
        ``#fromUrl``-family function (:func:`expressions.off_loop`); inline otherwise."""
        if not reaches_url(obj):
            return self.evaluate_for_stage(execution, stage, obj)
        root = self._root_copy(execution, stage)
        return await off_loop(obj, self.expressions.evaluate, copy.deepcopy(obj), root,
                              execution=copy.deepcopy(execution.to_json()),
                              stage=copy.deepcopy(stage.to_json()), skip=_skip,
                              timing=self.timing)

    def merge_summary(self, stage: Stage, summary: Mapping[str, Any], *,
                      replace: bool = False) -> None:
        """Store a pass's summary: ``replace`` (a whole-context pass: the last pass's summary
        is the stored one) or merged (a partial evaluation, e.g. fetched manifests). A
        summary a task produced itself (``TaskResult.summary``) survives later passes."""
        pinned = stage.scratch.get("task_summary")
        if replace and pinned:
            summary = {**pinned, **summary}
        if replace:
            ctx = {k: v for k, v in stage.context.items()
                   if k != "expressionEvaluationSummary"}
            exc = ctx.get("exception")
            if isinstance(exc, Mapping) and (exc.get("details") or {}).get(
                    "error") == "Failed Expression Evaluation":
                ctx.pop("exception")
            stage.context = jmap(ctx, deep=False)
        if not summary:
            return
        merged = dict(stage.context.get("expressionEvaluationSummary") or {})
        merged.update(summary)
        merged = jmap(merged, deep=False)
        errors = [str(e.get("description", "")) for entries in merged.values() for e in entries]
        ctx = dict(stage.context)
        ctx["expressionEvaluationSummary"] = merged
        exc = ctx.get("exception")
        if not isinstance(exc, Mapping) or (exc.get("details") or {}).get(
                "error") == "Failed Expression Evaluation":
            ctx["exception"] = {"details": {"error": "Failed Expression Evaluation",
                                            "errors": errors}}
        stage.context = jmap(ctx, deep=False)

    async def _evaluate_stage(self, execution: Execution, stage: Stage) -> None:
        """One whole-context pass (Orca: stage start, task run, task completion). Resolved
        values stay resolved; the stored summary is the last pass's."""
        source = {k: v for k, v in stage.context.items() if k not in NO_EVAL_KEYS}
        prior = stage.context.get("expressionEvaluationSummary")
        if not prior and not any("${" in str(v) for v in source.values()):
            return
        evaluated = await self.evaluate_for_stage_async(execution, stage, source)
        value = evaluated.value if isinstance(evaluated.value, Mapping) else source
        merged = dict(stage.context)
        merged.update(value)
        stage.context = jmap(merged, deep=False)
        self.merge_summary(stage, evaluated.summary, replace=True)

    # ---------------------------------------------------------------- creation

    async def prepare(self, execution: Execution) -> None:
        """The creation-time pass over the whole stage list and the trigger's artifacts
        (execution still null); in a worker thread when one can reach a ``#fromUrl``-family
        function (the execution is not started yet: nothing else touches it meanwhile)."""
        await off_loop([[s.context for s in execution.stages], execution.trigger.get("artifacts"),
                        execution.trigger.get("expectedArtifacts")],
                       self._prepare, execution, timing=self.timing)

    def _prepare(self, execution: Execution) -> None:
        trigger = copy.deepcopy(execution.trigger)
        root = self.expressions.creation_variables(trigger, trigger.get("parameters") or {})
        for stage in execution.stages:
            try:
                evaluated = self.expressions.evaluate(stage.context, root, skip=_skip)
            except ExpressionsUnavailable:
                raise
            if isinstance(evaluated.value, Mapping):
                stage.context = jmap(dict(evaluated.value), deep=False)
        # Same pass, same trigger as written; a failed expression stays as written too
        # (features/artifact-expressions/).
        root["templateVariables"] = execution.pipeline.get("templateVariables") or {}
        for key in ("artifacts", "expectedArtifacts", "resolvedExpectedArtifacts"):
            if key in trigger:
                execution.trigger[key] = self.expressions.evaluate(trigger[key], root).value

    # ------------------------------------------------------------------- running

    def start(self, execution: Execution) -> asyncio.Task[None]:
        run = _ExecutionRun(execution)
        run.pushed = next(self._pushes)  # the trigger pushes StartExecution
        self.runs[execution.id] = run
        ahead = self._ahead(execution)
        if ahead:  # the state entity shows the queueing from the trigger on (decided again
            execution.waiting_behind = ahead  # when StartExecution is handled)
            self.changed(execution, now=True)
        run.main = asyncio.create_task(self._run(run), name=f"execution-{execution.id}")
        return run.main

    async def wait(self, execution_id: str, timeout: float | None = None) -> None:
        run = self.runs.get(execution_id)
        if run is not None:
            await asyncio.wait_for(run.done.wait(), timeout)

    # ------------------------------------------------------ limitConcurrent queue

    def _ahead(self, ex: Execution) -> list[str]:
        """Executions of the same pipeline config this one waits behind: RUNNING ones (Orca
        ``OrcaMessageHandler.shouldQueue``, orca-queue 2.19.0) and ones handed back by
        ``StartWaitingExecutions`` whose ``StartExecution`` was pushed before this one's.
        Orca handles that earlier message first, so it is RUNNING by the time this one's
        ``shouldQueue`` runs (a trigger in the ``start_waiting`` window queues behind it)."""
        cid = ex.pipeline_config_id
        if not ex.limit_concurrent or not cid:
            return []
        own = self.runs.get(ex.id)
        mine = own.pushed if own is not None else 0
        ahead = []
        for o in self.store.executions.values():
            if o.id == ex.id or o.pipeline_config_id != cid:
                continue
            other = self.runs.get(o.id)
            if o.status == RUNNING or (other is not None and other.starting
                                       and other.pushed < mine):
                ahead.append(o.id)
        return ahead

    def _should_queue(self, ex: Execution) -> bool:
        return bool(self._ahead(ex))

    async def _admit(self, run: _ExecutionRun) -> bool:
        """Orca ``StartExecutionHandler``: start (True), queue behind a running execution of
        the same config until ``StartWaitingExecutions`` hands it back (then decide again),
        or terminate a canceled one: ``ExecutionComplete`` (an Echo event) and
        ``StartWaitingExecutions`` for the next one (False)."""
        ex = run.execution
        while True:
            if ex.status != NOT_STARTED or ex.canceled:
                if ex.status == CANCELED or ex.canceled:
                    self.emit("pipeline:failed", ex)
                    self._start_waiting(ex)
                return False
            ahead = self._ahead(ex)
            if not ahead:
                ex.waiting_behind = None
                return True
            cid = str(ex.pipeline_config_id)
            run.waiting = asyncio.get_running_loop().create_future()
            self.pending.setdefault(cid, []).append(run)
            ex.waiting_behind = ahead
            self.changed(ex, now=True)
            log.info("queueing %s %s %s", ex.application, ex.name, ex.id)
            verdict = await run.waiting
            run.waiting = None
            ex.waiting_behind = None
            self.changed(ex, now=True)
            if verdict == "drop":
                return False
            # StartWaitingExecutions -> StartExecution, handled again (assumed delay)
            run.pushed, run.starting = next(self._pushes), True
            try:
                await self.timing.sleep(self.timing.start_waiting)
            finally:
                run.starting = False

    def _completed(self, run: _ExecutionRun) -> None:
        """``CompleteExecutionHandler`` pushes ``StartWaitingExecutions`` once the execution
        is complete (once per execution here; Orca may push it again for a repeated
        ``CompleteExecution``: not modelled)."""
        if run.released:
            return
        run.released = True
        self._start_waiting(run.execution)

    def _start_waiting(self, ex: Execution) -> None:
        """Orca ``StartWaitingExecutionsHandler``: ``purgeQueue = !keepWaitingPipelines`` of
        the execution that just completed. Purging starts the newest waiting execution and
        cancels the others (oldest first: ``CancelExecution`` by ``spinnaker`` with Orca's
        reason, an ``ExecutionComplete`` each); otherwise the oldest starts."""
        queue = self.pending.get(str(ex.pipeline_config_id)) or []
        queue[:] = [r for r in queue if r.waiting is not None and not r.waiting.done()]
        if not queue:
            return
        if not ex.keep_waiting_pipelines:
            chosen = queue.pop()
            dropped, queue[:] = list(queue), []
            for other in dropped:
                self._drop_waiting(other)
        else:
            chosen = queue.pop(0)
        assert chosen.waiting is not None
        chosen.waiting.set_result("start")

    def _drop_waiting(self, run: _ExecutionRun) -> None:
        ex = run.execution
        # RedisExecutionRepository.cancel: canceled/canceledBy/cancellationReason, and a
        # NOT_STARTED execution becomes CANCELED (no endTime).
        ex.canceled = True
        ex.canceled_by = "spinnaker"
        ex.cancellation_reason = PURGED_REASON
        if ex.status == NOT_STARTED:
            ex.status = CANCELED
        self.changed(ex, now=True)
        self.emit("pipeline:failed", ex)  # CancelExecutionHandler publishes ExecutionComplete
        assert run.waiting is not None
        run.waiting.set_result("drop")

    async def _run(self, run: _ExecutionRun) -> None:
        ex = run.execution
        try:
            await self.timing.sleep(self.timing.execution_start)
            if not await self._admit(run):
                return
            ex.status = RUNNING
            ex.start_time = now_ms()
            self.changed(ex, now=True)
            self.emit("pipeline:starting", ex)
            await self.timing.sleep(self.timing.execution_start)
            await self._schedule(run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported on the execution
            log.exception("execution %s failed inside the emulator", ex.id)
            if ex.status not in COMPLETED:
                ex.status = TERMINAL
                ex.end_time = now_ms()
                for stage in ex.stages:
                    if stage.status == RUNNING:
                        stage.status = TERMINAL
                        stage.end_time = now_ms()
                        stage.context = jmap({**stage.context, "exception": {
                            "details": {"error": "Mockyard emulator error",
                                        "errors": [f"{type(exc).__name__}: {exc}"]}}},
                            deep=False)
                self.changed(ex, now=True)
                self._completed(run)
                self.emit("pipeline:failed", ex)
        finally:
            if ex.start_time is not None:
                self._completed(run)  # safety net: every started execution releases waiters
            # Spawned jobs are Clouddriver-side operations (a deployManifest's kato task):
            # ending or canceling the Orca execution does not stop them. They run to completion
            # (failures/deploy-namespace-missing: deployA is CANCELED, yet its kato task applied
            # all four objects); only a reset (cancel_all) interrupts them.
            for task in run.stage_tasks.values():
                if not task.done():
                    task.cancel()
            # "Settled" includes those Clouddriver-side jobs: what they apply is part of the
            # run's outcome (the ledger, the applied objects).
            spawned = [t for t in run.spawned if not t.done()]
            if spawned:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.gather(*spawned, return_exceptions=True)
            self.store.flush_executions()
            run.done.set()

    def _ready(self, run: _ExecutionRun) -> list[Stage]:
        ex = run.execution
        ready = []
        for stage in ex.stages:
            if stage.status != NOT_STARTED or stage.id in run.stage_tasks or stage.synthetic:
                continue
            parents = [ex.stage(r) for r in stage.requisite_stage_ref_ids]
            if all(p is not None and p.status in SUCCESSFUL for p in parents):
                ready.append(stage)
        return ready

    async def _schedule(self, run: _ExecutionRun) -> None:
        ex = run.execution
        first = True
        while True:
            if not run.halted and not ex.canceled:
                for stage in self._ready(run):
                    run.stage_tasks[stage.id] = asyncio.create_task(
                        self._stage(run, stage, delay=self.timing.stage_to_downstream
                                    if not first else 0.0))
            first = False
            # A stage abandoned in a blocked synchronous call does not hold up the end of an
            # execution that already finished (it stays RUNNING, cancel-mid-run).
            pending = [t for sid, t in run.stage_tasks.items() if not t.done()
                       and not (sid in run.abandoned and ex.status in COMPLETED)]
            if not pending:
                break
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if ex.status not in COMPLETED:
            await self.timing.sleep(self.timing.execution_end)
            # CompleteExecutionHandler: top-level stages decide; a STOPPED stage asking to
            # complete the other branches first (any stage, synthetic ones included:
            # check-preconditions/complete-other-branches-then-fail) overrides success.
            statuses = {s.status for s in ex.top_level()}
            override = any(s.status == STOPPED and _truthy(
                s.context.get("completeOtherBranchesThenFail")) for s in ex.stages)
            if TERMINAL in statuses or run.fail_at_end or override:
                ex.status = TERMINAL
            elif ex.canceled:
                ex.status = CANCELED
            else:
                ex.status = SUCCEEDED
            ex.end_time = now_ms()
            self.changed(ex, now=True)
            self._completed(run)
            await self.timing.sleep(self.timing.complete_event)
            self.emit("pipeline:complete" if ex.status == SUCCEEDED else "pipeline:failed", ex)

    async def _stage(self, run: _ExecutionRun, stage: Stage, *, delay: float) -> None:
        """One stage; an exception outside its tasks' ``run_task`` (an emulator error, e.g.
        in a stage type's ``tasks()`` or in applying a task result) makes the stage
        ``TERMINAL`` and fails the execution like any terminal stage (assumed)."""
        try:
            await self._run_stage(run, stage, delay=delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported on the stage
            log.exception("stage %s of execution %s failed inside the emulator", stage.name,
                          run.execution.id)
            self._emulator_error(run, stage, exc)

    def _emulator_error(self, run: _ExecutionRun, stage: Stage, exc: Exception) -> None:
        ex = run.execution
        if stage.status not in COMPLETED:
            for task in stage.tasks:
                if task.status == RUNNING:
                    task.status = TERMINAL
                    task.end_time = now_ms()
            stage.status = TERMINAL
            stage.end_time = now_ms()
            stage.context = jmap({**stage.context, "exception": {
                "details": {"error": "Mockyard emulator error",
                            "errors": [f"{type(exc).__name__}: {exc}"]}}}, deep=False)
            self.changed(ex, now=True)
            self.emit("stage:failed", ex, stage)
        if ex.status not in COMPLETED:
            self._fail_execution(run, stage)

    async def _run_stage(self, run: _ExecutionRun, stage: Stage, *, delay: float) -> None:
        ex = run.execution
        if delay:
            await self.timing.sleep(delay)
        if run.halted or ex.canceled:
            return
        # stageEnabled (failures/stage-disabled-expression): evaluated before the stage starts.
        enabled = stage.context.get("stageEnabled")
        if isinstance(enabled, Mapping) and enabled.get("type") == "expression":
            value = enabled.get("expression")
            # Text without ${} is evaluated wrapped and left as written in the context
            # (check-preconditions/stage-enabled-false); a ${} expression was replaced by
            # an evaluation pass (stored as a boolean).
            plain = isinstance(value, str) and "${" not in value
            if isinstance(value, str) and "${" in value:
                value = (await self.evaluate_for_stage_async(ex, stage, value)).value
            elif isinstance(value, str) and value.strip():
                text = "${" + value + "}"
                root = self._root_copy(ex, stage) if reaches_url(text) else \
                    self.root_variables(ex, stage)
                value = (await off_loop(text, self.expressions.evaluate, text, root,
                                        timing=self.timing)).value
            if isinstance(value, bool) or (isinstance(value, str) and
                                           value.lower() in ("true", "false")):
                if not plain:
                    stage.context = jmap({**stage.context, "stageEnabled": {
                        **enabled, "expression": _truthy(value)}}, deep=False)
                if not _truthy(value):
                    stage.status = SKIPPED
                    stage.end_time = now_ms()
                    self.changed(ex)
                    self.emit("stage:skipped", ex, stage)
                    return
        stage_type = self.registry.for_stage(ex, stage)
        stage.status = RUNNING
        stage.start_time = now_ms()
        stage.scratch["started"] = self.timing.now()
        planning = stage_type.planning_error(stage) if stage_type is not None else None
        if planning is not None:
            # StartStageHandler: an exception while planning (e.g. Orca's stage resolver
            # finding no builder) -> exception + beforeStagePlanningFailed, CompleteStage.
            stage.status = TERMINAL
            stage.end_time = now_ms()
            stage.context = jmap({**stage.context, "exception": planning,
                                  "beforeStagePlanningFailed": True}, deep=False)
            self.changed(ex, now=True)
            self.emit("stage:failed", ex, stage)
            self._fail_execution(run, stage)
            return
        if stage_type is None:
            stage.status = TERMINAL
            stage.end_time = now_ms()
            stage.context = jmap({**stage.context, "exception": {"details": {
                "error": "Mockyard: unsupported stage type",
                "errors": [f"stage type {stage.type!r} is not implemented by the emulator"]}}},
                deep=False)
            self.changed(ex, now=True)
            self._fail_execution(run, stage)
            return
        await self._evaluate_stage(ex, stage)
        children = self._plan_before_stages(ex, stage, stage_type)
        stage.tasks = stage_type.tasks(stage)
        self.changed(ex)
        self.emit("stage:starting", ex, stage)
        final = SUCCEEDED
        if children:
            final = await self._run_before_stages(run, stage, children)
            if final not in SUCCESSFUL or not stage.tasks:
                await self._finish_stage(run, stage, final, own_tasks=False)
                return
        srun = StageRun(self, ex, stage)
        run.stage_runs[stage.id] = srun
        await self.timing.sleep(self.timing.stage_to_task)
        for i, task in enumerate(stage.tasks):
            if i:
                await self.timing.sleep(self.timing.task_gap)
            if ex.status in COMPLETED:
                # The execution failed while this stage was between tasks: it is canceled
                # with the siblings (exec-by-id: the next task CANCELED).
                try:
                    await srun.sleep(1e9)
                except Canceled:
                    self._cancel_stage(run, stage, task)
                return
            task.status = RUNNING
            task.start_time = now_ms()
            await self._evaluate_stage(ex, stage)  # RunTaskHandler's pass
            self.changed(ex)
            self.emit("task:starting", ex, stage, task)
            try:
                result = await self._run_task_timed(srun, stage_type, stage, task)
            except Canceled:
                self._cancel_stage(run, stage, task)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - becomes the task's failure
                log.exception("stage %s task %s raised", stage.name, task.name)
                result = TaskResult.fail(exception={"details": {
                    "error": "Unexpected Task Failure",
                    "errors": [f"{type(exc).__name__}: {exc}"]}})
            if stage.id in run.abandoned and ex.status in COMPLETED:
                return  # a blocked call returned after the execution ended: stays RUNNING
            await self._apply_result(stage, result)
            if result.status == SUCCEEDED:
                task.status = SUCCEEDED
                task.end_time = now_ms()
                self.changed(ex)
                self.emit("task:complete", ex, stage, task)
                continue
            final = self._failure_status(stage)
            task.status = final if final != TERMINAL else TERMINAL
            task.end_time = now_ms()
            self.changed(ex)
            self.emit("task:complete" if task.status == STOPPED else "task:failed", ex, stage,
                      task)
            break
        await self._finish_stage(run, stage, final)

    # ------------------------------------------------------------------ timeouts

    def _parent_with_timeout(self, ex: Execution, stage: Stage) -> tuple[Stage, float] | None:
        """``StageExecutionImpl.getParentWithTimeout``: this stage or the nearest parent
        whose context has a numeric ``stageTimeoutMs`` (a string, e.g. an unevaluated
        expression, does not count). Returns the stage and the timeout in seconds."""
        current: Stage | None = stage
        while current is not None:
            value = current.context.get("stageTimeoutMs")
            if isinstance(value, int | float) and not isinstance(value, bool):
                return current, float(value) / 1000.0
            current = ex.stage_by_id(current.parent_stage_id) \
                if current.parent_stage_id else None
        return None

    def _timeout_of(self, ex: Execution, stage: Stage, stage_type: Any, task: Task
                    ) -> tuple[float, Any] | None:
        """Orca ``RunTaskHandler.checkForTimeout`` (orca-queue 2.19.0): the stage timeout,
        counted from the start of the stage that carries ``stageTimeoutMs``, then the task's
        own timeout (``TaskDef.timeout``; an ``overridable`` task takes the stage timeout
        instead). Returns (emulated deadline, exception builder) or None."""
        from mockyard.spinnaker.stages.webhook import stage_timeout_exception, timeout_exception

        now = self.timing.now()
        found = self._parent_with_timeout(ex, stage)
        candidates: list[tuple[float, Any]] = []
        if found is not None:
            owner, seconds = found
            start = float(owner.scratch.get("started", now))
            candidates.append((start + seconds, lambda: stage_timeout_exception(
                stage.name, self.timing.now() - start, task.name)))
        try:
            tdef = stage_type.task_def(task)
        except (IndexError, ValueError, AttributeError, TypeError):
            tdef = None
        if tdef is not None and tdef.timeout is not None:
            limit = float(getattr(self.timing, tdef.timeout) if isinstance(tdef.timeout, str)
                          else tdef.timeout)
            if tdef.overridable and found is not None:
                limit = found[1]
            cls = tdef.implementing_class.rsplit(".", 1)[-1]
            candidates.append((now + limit, lambda: timeout_exception(
                stage.name, self.timing.now() - now, limit, task_class=cls,
                operation=task.name)))
        if not candidates:
            return None
        return min(candidates, key=lambda c: c[0])

    async def _run_task_timed(self, srun: StageRun, stage_type: Any, stage: Stage,
                              task: Task) -> TaskResult:
        """Run a task under its timeout. Orca checks it only when a task runs (before its
        first execution and after each backoff), so a timed-out task fails at its first
        run after the deadline (features/timeouts: a judgment polled every 15 s with a 20 s
        timeout fails after 30 s; a 120 s wait with a 20 s timeout runs 120 s, then fails).
        The emulator's equivalent of "runs again" is the end of a ``StageRun.sleep``. A
        timed-out task fails with Orca's ``TimeoutException`` (``failureStatus`` decides
        the status: TERMINAL, or FAILED_CONTINUE with ``continuePipeline``), or succeeds
        with ``markSuccessfulOnTimeout``."""
        limit = self._timeout_of(srun.execution, stage, stage_type, task)
        if limit is None:
            return await stage_type.run_task(srun, task)
        deadline, build = limit

        def timed_out() -> TaskResult:
            if _truthy(stage.context.get("markSuccessfulOnTimeout")):
                return TaskResult.ok()
            return TaskResult.fail(exception=build())

        if self.timing.now() > deadline:
            return timed_out()
        srun.deadline = deadline
        try:
            return await stage_type.run_task(srun, task)
        except TimedOut:
            return timed_out()
        finally:
            srun.deadline = None

    async def _finish_stage(self, run: _ExecutionRun, stage: Stage, final: str, *,
                            own_tasks: bool = True) -> None:
        ex = run.execution
        await self.timing.sleep(self.timing.stage_end if own_tasks
                                else self.timing.continue_parent)
        if _truthy(stage.context.get("failOnFailedExpressions")) and \
                stage.context.get("expressionEvaluationSummary"):
            final = TERMINAL
        if final != SUCCEEDED:
            self._merge_failure_exception(stage)
        stage.status = final
        stage.end_time = now_ms()
        self.changed(ex)
        if stage.id not in run.silent or final == CANCELED:
            self.emit("stage:complete" if final == SUCCEEDED else "stage:failed", ex, stage)
        if stage.synthetic:
            return  # the parent decides (ContinueParentStage / CompleteStage of the parent)
        if final == TERMINAL:
            self._fail_execution(run, stage)
        elif final == STOPPED and _truthy(stage.context.get("completeOtherBranchesThenFail")):
            run.fail_at_end = True

    # ---------------------------------------------------------- synthetic stages

    def _plan_before_stages(self, ex: Execution, stage: Stage, stage_type: Any) -> list[Stage]:
        """Orca ``StageDefinitionBuilder.beforeStages``: one stage per spec, refId
        ``<parent><n``, inserted right before the parent (stages/check-preconditions:
        ``1<1``, ``1<2``, then ``1``)."""
        specs = stage_type.before_stages(stage)
        if not specs:
            return []
        created: list[Stage] = []
        for n, spec in enumerate(specs, start=1):
            mark = "<" if spec.owner == "STAGE_BEFORE" else ">"
            ref = f"{stage.ref_id}{mark}{n}"
            requisite = [f"{stage.ref_id}{mark}{i + 1}" for i in spec.after]
            child = Stage(id=ulid(), ref_id=ref, type=spec.type, name=spec.name,
                          requisite_stage_ref_ids=requisite,
                          context=jmap(dict(spec.context), deep=False),
                          config=dict(spec.context), parent_stage_id=stage.id,
                          synthetic_stage_owner=spec.owner)
            created.append(child)
        index = ex.stages.index(stage)
        ex.stages[index:index] = created
        return created

    async def _run_before_stages(self, run: _ExecutionRun, parent: Stage,
                                 children: list[Stage]) -> str:
        """Run the synthetic before-stages (in parallel, honouring their own requisites)
        and return the parent's status from theirs.

        Orca: a failed child completes the parent at once (``CompleteStage(parent)``); a
        successful one sends ``ContinueParentStage(parent)``, handled ``continue_parent``
        later. If siblings are still running then, the message is re-queued
        ``continue_parent_retry`` later, and identical messages sent meanwhile are
        dropped (keiko de-duplication): check-preconditions/expression-pass-several, three
        children 80 ms apart, parent complete 5.1 s after them; composite/success, two
        children 18 ms apart, 0.1 s after."""
        ex = run.execution
        by_ref = {c.ref_id: c for c in children}
        done_at: dict[str, float] = {}
        tasks: dict[str, asyncio.Task[None]] = {}

        def start_ready() -> None:
            for child in children:
                if child.ref_id in tasks:
                    continue
                reqs = [by_ref[r] for r in child.requisite_stage_ref_ids if r in by_ref]
                if all(r.status in SUCCESSFUL for r in reqs):
                    task = asyncio.create_task(self._stage(
                        run, child, delay=self.timing.synthetic_start if not reqs
                        else self.timing.stage_to_downstream))
                    tasks[child.ref_id] = task
                    run.stage_tasks[child.id] = task

        start_ready()
        while True:
            pending = [t for ref, t in tasks.items() if not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for ref, t in tasks.items():
                if t.done() and ref not in done_at:
                    done_at[ref] = self.timing.now()
            failed = [c for c in children if c.status in (TERMINAL, STOPPED, CANCELED)]
            if failed:
                break
            start_ready()
        statuses = [c.status for c in children]
        if ex.canceled or (run.halted and any(s == NOT_STARTED for s in statuses)):
            return CANCELED  # canceled with the execution (children may never have started)
        if any(s in (TERMINAL, STOPPED, CANCELED) for s in statuses) or len(done_at) < len(
                children):
            return self._determine_status(parent, statuses)
        finish = self._continue_parent_time(sorted(done_at.values()))
        wait = finish - self.timing.now() - self.timing.continue_parent
        if wait > 0:
            await self.timing.sleep(wait)
        return self._determine_status(parent, [c.status for c in children])

    def _continue_parent_time(self, completions: list[float]) -> float:
        """When the parent's ``ContinueParentStage`` finds every child complete."""
        last = completions[-1]
        cp, retry = self.timing.continue_parent, self.timing.continue_parent_retry
        pending: float | None = None
        for t in completions:
            m = t + cp
            while pending is not None and pending <= m:
                if pending >= last:
                    return pending
                pending += retry
            if pending is not None:
                continue  # de-duplicated: an identical message is already scheduled
            if m >= last:
                return m
            pending = m + retry
        assert pending is not None
        while pending < last:
            pending += retry
        return pending

    def _determine_status(self, stage: Stage, statuses: list[str]) -> str:
        """Orca ``CompleteStageHandler.determineStatus`` over synthetic-stage and task
        statuses."""
        statuses = statuses + [t.status for t in stage.tasks]
        if TERMINAL in statuses:
            return self._failure_status(stage)
        if STOPPED in statuses:
            return STOPPED
        if CANCELED in statuses:
            return CANCELED
        if FAILED_CONTINUE in statuses:
            return FAILED_CONTINUE
        if statuses and all(s == SUCCEEDED for s in statuses):
            return SUCCEEDED
        if all(s in (SUCCEEDED, SKIPPED) for s in statuses):
            return SUCCEEDED
        return TERMINAL

    async def _apply_result(self, stage: Stage, result: TaskResult) -> None:
        ctx = dict(stage.context)
        ctx.update(result.context)
        if result.exception is not None:
            ctx["exception"] = result.exception
        stage.context = jmap(ctx, deep=False)
        if result.summary:
            stage.scratch["task_summary"] = dict(result.summary)
            self.merge_summary(stage, result.summary)
        if result.outputs:
            out = dict(stage.outputs)
            out.update(copy.deepcopy(result.outputs))
            stage.outputs = out
        # CompleteTaskHandler's pass (and RunTaskHandler's before the next task): fetched
        # manifests are evaluated in the context while the outputs keep what the task wrote
        # (variants/skip-expression-evaluation); an error text quoting a failed URL
        # expression gets its own summary entry (expressions/expr-lenient-fields).
        await self._evaluate_stage(self._execution_of(stage), stage)

    @staticmethod
    def _merge_failure_exception(stage: Stage) -> None:
        """A failed stage whose summary has entries: the task's exception errors followed by
        the expression errors (webhook-500-default: the task event still has the
        TimeoutException, the stage event the merged form)."""
        summary = stage.context.get("expressionEvaluationSummary")
        exc = stage.context.get("exception")
        if not summary or not isinstance(exc, Mapping) or (exc.get("details") or {}).get(
                "error") == "Failed Expression Evaluation":
            return
        errors = list((exc.get("details") or {}).get("errors") or [])
        errors += [str(e.get("description", "")) for entries in summary.values()
                   for e in entries]
        stage.context = jmap({**stage.context, "exception": {"details": {"errors": errors}}},
                             deep=False)

    def _execution_of(self, stage: Stage) -> Execution:
        for run in self.runs.values():
            if any(s is stage for s in run.execution.stages):
                return run.execution
        raise KeyError(stage.id)

    @staticmethod
    def _failure_status(stage: Stage) -> str:
        """Orca ``StageExecution.failureStatus``: ``continuePipeline`` first, then
        ``failPipeline`` (absent counts as true). ``completeOtherBranchesThenFail`` does not
        change the stage status (check-preconditions/stage-level-failure-flags: with
        ``failPipeline: true`` the stage is TERMINAL); Deck sends it with
        ``failPipeline: false`` (failures/webhook-500-complete-other-branches)."""
        ctx = stage.context
        if _truthy(ctx.get("continuePipeline")):
            return FAILED_CONTINUE
        if "failPipeline" in ctx and ctx.get("failPipeline") is not None and \
                not _truthy(ctx.get("failPipeline")):
            return STOPPED
        return TERMINAL

    def _cancel_stage(self, run: _ExecutionRun, stage: Stage, task: Task) -> None:
        ex = run.execution
        task.status = CANCELED
        task.end_time = now_ms()
        stage.status = CANCELED
        if _truthy(stage.context.get("failOnFailedExpressions")) and \
                stage.context.get("expressionEvaluationSummary"):
            stage.status = TERMINAL  # expr-lenient-fields: task CANCELED, stage TERMINAL
        stage.end_time = now_ms()
        self.changed(ex)
        stage_type = self.registry.for_stage(ex, stage)
        if stage.id not in run.silent or (stage_type is not None and
                                          stage_type.task_event_when_sibling_fails):
            self.emit("task:failed", ex, stage, task)
        # Siblings canceled after a failure get only the stage event
        # (variants/skip-expression-evaluation).
        self.emit("stage:failed", ex, stage)

    def _fail_execution(self, run: _ExecutionRun, stage: Stage) -> None:
        """A stage failed the pipeline: TERMINAL now, cancel running siblings shortly after."""
        ex = run.execution
        if run.halted:
            return
        run.halted = True
        ex.status = TERMINAL
        ex.end_time = now_ms()
        self.changed(ex, now=True)
        self._completed(run)

        async def finish() -> None:
            await self.timing.sleep(self.timing.complete_event)
            self.emit("pipeline:failed", ex)
            await self.timing.sleep(max(self.timing.cancel_siblings - self.timing.complete_event,
                                        0.0))
            for sid, srun in list(run.stage_runs.items()):
                st = ex.stage_by_id(sid)
                if st is not None and st.status == RUNNING:
                    if srun.interruptible:
                        run.silent.add(sid)
                        srun.cancel()
                    else:
                        run.abandoned.add(sid)

        run.stage_tasks["__finish__"] = asyncio.create_task(finish())

    # ------------------------------------------------------------- stage update

    def update_stage(self, execution: Execution, stage: Stage, values: Mapping[str, Any], *,
                     user: str = "anonymous") -> None:
        """Orca ``updatePipelineStage``: ``context.putAll(values)``, ``lastModified`` and the
        deprecated ``lastModifiedBy`` (insertion order until the next evaluation pass
        rebuilds the map: stages/wait/skip-remaining-wait/04). A running task sees the new
        context the next time it looks (``wait`` polls every second; a stage type may
        override ``StageType.on_update`` to react, as manualJudgment does)."""
        ctx = dict(stage.context)
        ctx.update(copy.deepcopy(dict(values)))
        ctx["lastModifiedBy"] = user
        stage.context = ctx
        stage.last_modified = {"user": user,
                               "allowedAccounts": list(execution.allowed_accounts),
                               "lastModifiedTime": now_ms()}
        stage_type = self.registry.for_stage(execution, stage)
        run = self.runs.get(execution.id)
        if stage_type is not None:
            stage_type.on_update(run.stage_runs.get(stage.id) if run else None, stage,
                                 dict(values))
        self.changed(execution, now=True)

    # -------------------------------------------------------------------- cancel

    async def cancel(self, execution: Execution, *, user: str = "anonymous",
                     reason: str | None = None, announce: bool = True) -> None:
        """``announce``: the immediate ``orca:pipeline:failed`` of a user's cancel; a child
        canceled by its parent pipeline gets only the final one (stages/pipeline/
        cancel-parent-while-child-runs)."""
        run = self.runs.get(execution.id)
        if execution.status in COMPLETED or run is None:
            return
        execution.canceled = True
        execution.canceled_by = user
        if reason:
            execution.cancellation_reason = reason
        if execution.status == NOT_STARTED:
            # Waiting (limitConcurrent) or not started yet: RedisExecutionRepository.cancel
            # makes it CANCELED now (no endTime); it stays in the pending queue and, when
            # its turn comes, StartExecutionHandler.terminate emits another ExecutionComplete
            # and starts the next waiting execution.
            execution.status = CANCELED
            self.changed(execution, now=True)
            if announce:
                self.emit("pipeline:failed", execution)
            if run.waiting is not None:
                run.done.set()  # settled: nothing more happens until its turn
            return
        self.changed(execution, now=True)
        if announce:
            self.emit("pipeline:failed", execution)
        canceled_any = False
        waits: list[Awaitable[Any]] = []
        for sid, srun in list(run.stage_runs.items()):
            stage = execution.stage_by_id(sid)
            if stage is not None and stage.status == RUNNING and not srun.interruptible:
                run.abandoned.add(sid)
            elif stage is not None and stage.status == RUNNING:
                srun.cancel()
                canceled_any = True
                if sid in run.stage_tasks:
                    waits.append(run.stage_tasks[sid])
        if not canceled_any:
            return
        for w in waits:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await w
        if execution.status not in COMPLETED:
            execution.status = CANCELED
            execution.end_time = now_ms()
            self.changed(execution, now=True)
            self._completed(run)
            self.emit("pipeline:failed", execution)

    async def cancel_all(self, timeout: float = 5.0) -> None:
        """Reset: stop every running execution at once (no events of the old epoch matter)."""
        mains: list[asyncio.Task[Any]] = []
        self.pending.clear()  # the queue goes with the executions
        for run in list(self.runs.values()):
            run.released = True
            ex = run.execution
            if ex.status not in COMPLETED:
                ex.canceled = True
                ex.status = CANCELED
                ex.end_time = now_ms()
            for task in list(run.stage_tasks.values()) + list(run.spawned):
                task.cancel()
            # Wait for interrupted Clouddriver operations too: nothing may be applied after
            # the reset's ledger deletion.
            mains += [t for t in run.spawned if not t.done()]
            if run.main is not None and not run.main.done():
                run.main.cancel()
                mains.append(run.main)
        if mains:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait(mains, timeout=timeout)
        self.runs.clear()

