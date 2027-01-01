"""``pipeline``: start another pipeline (``startPipeline``) and, with ``waitForCompletion``,
follow it (``monitorPipeline``).

Recordings (``stages/pipeline/``, parent run-final.json and child-final.json of six cases):

* the child's trigger: ``type: pipeline``, ``correlationId``
  ``<parent id>_<stage id>_<child config id>_<parent startTime>``, ``user: anonymous``,
  ``parameters`` = evaluated ``pipelineParameters`` (child defaults for the rest),
  ``artifacts``/``notifications`` empty, ``rebake``/``dryRun``/``strategy`` false, the whole
  ``parentExecution`` as it was when the task ran, ``parentPipelineStageId``; the child has no
  ``origin``;
* the stage context gains ``executionId``, ``executionName`` and, while monitoring, ``status``
  (the child's status at the last poll: polls every ~15 s); the child's stage outputs become the
  stage's outputs;
* child TERMINAL -> monitorPipeline fails (TERMINAL / STOPPED / FAILED_CONTINUE per
  ``failPipeline``/``continuePipeline``) with ``exception {details: {errors}, source:
  {executionId, stageIndex, stageName, stageId}}`` naming the failed child stage; unless the
  parent continues, the child is then marked ``canceled`` by ``parent pipeline`` (its status
  stays);
* ``waitForCompletion: false`` -> SUCCEEDED after startPipeline, no ``status``;
* canceling the parent cancels the child (``canceledBy: parent pipeline``).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.model import (
    CANCELED,
    COMPLETED,
    FAILED_CONTINUE,
    SUCCEEDED,
    Execution,
    Task,
    jmap,
)
from mockyard_emulators.spinnaker.stages import Canceled, StageRun, StageType, TaskDef, TaskResult

P = "com.netflix.spinnaker.orca.front50.tasks"
START = TaskDef("startPipeline", f"{P}.StartPipelineTask")
MONITOR = TaskDef("monitorPipeline", f"{P}.MonitorPipelineTask")
POLL = 15.0
"""MonitorPipelineTask backoff (recorded: the monitor ends ~15 s after its start or its last
poll once the child finished)."""
PARENT = "parent pipeline"


def _truthy(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


class PipelineStage(StageType):
    type = "pipeline"
    supported_keys = frozenset({"application", "pipeline", "pipelineParameters",
                                "waitForCompletion", "notifications", "stageEnabled",
                                "failPipeline", "continuePipeline",
                                "completeOtherBranchesThenFail", "failOnFailedExpressions",
                                "comments"})

    def tasks(self, stage: Any) -> list[Task]:
        defs = [START, MONITOR] if _truthy(stage.context.get("waitForCompletion"), True) \
            else [START]
        n = len(defs)
        return [Task(str(i + 1), d.name, d.implementing_class, stage_start=i == 0,
                     stage_end=i == n - 1) for i, d in enumerate(defs)]

    def task_def(self, task: Task) -> TaskDef:
        return START if task.name == "startPipeline" else MONITOR

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        if not stage.get("pipeline"):
            return ["pipeline stage without a pipeline id"]
        return []

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        try:
            if task.name == "startPipeline":
                return await self._start(run)
            return await self._monitor(run)
        except Canceled:
            await self._cancel_child(run)
            raise

    # ------------------------------------------------------------------- start

    async def _start(self, run: StageRun) -> TaskResult:
        emu = run.services.emulator
        ctx = run.context
        app = str(ctx.get("application") or run.execution.application)
        ident = str(ctx.get("pipeline") or "")
        cfg = emu.store.find_pipeline(app, ident)
        if cfg is None:
            return TaskResult.fail(exception={"details": {
                "error": "Unexpected Task Failure",
                "errors": [f"Pipeline configuration not found (id: {ident})"]}})
        parent = run.execution
        params = copy.deepcopy(dict(ctx.get("pipelineParameters") or {}))
        trigger: dict[str, Any] = {
            "type": "pipeline",
            "correlationId": f"{parent.id}_{run.stage.id}_{cfg.get('id')}_"
                             f"{parent.start_time}",
            "user": parent.user or "anonymous",
            "parameters": params,
            "artifacts": [], "notifications": [], "rebake": False, "dryRun": False,
            "strategy": False,
            "parentExecution": parent.to_json(),
            "parentPipelineStageId": run.stage.id,
            "resolvedExpectedArtifacts": [], "expectedArtifacts": [],
        }
        from mockyard_emulators.spinnaker.gate import PIPELINE_STAGE, GateHttpError

        try:
            # StartPipelineTask.getUser: the child runs as the parent's authenticated user
            from mockyard_emulators.spinnaker.auth import Identity, enabled

            identity = (Identity(parent.user or "anonymous", list(parent.allowed_accounts))
                        if enabled(emu) else None)
            child = await emu.create_execution(cfg, {}, PIPELINE_STAGE, trigger=trigger,
                                               identity=identity)
        except GateHttpError as exc:
            text = exc.response.body.decode(errors="replace")[:500]
            return TaskResult.fail(exception={"details": {
                "error": "Unexpected Task Failure",
                "errors": [f"could not start pipeline {cfg.get('name')}: {text}"]}})
        run.stage.scratch["child"] = child
        # Orca's task returns once the child is queued and started (recorded: the child is
        # RUNNING at the monitor's first poll).
        await run.sleep(0.3)
        return TaskResult.ok({"executionId": child.id, "executionName": child.name})

    # ----------------------------------------------------------------- monitor

    def _child(self, run: StageRun) -> Execution | None:
        child = run.stage.scratch.get("child")
        if child is None:
            eid = run.context.get("executionId")
            child = run.services.emulator.store.executions.get(str(eid)) if eid else None
        return child

    async def _monitor(self, run: StageRun) -> TaskResult:
        child = self._child(run)
        if child is None:
            return TaskResult.fail(exception={"details": {
                "error": "Unexpected Task Failure", "errors": ["child execution not found"]}})
        while True:
            run.update({"status": child.status})
            if child.status in COMPLETED:
                break
            await run.sleep(POLL)
        outputs: dict[str, Any] = {}
        for s in child.stages:
            outputs.update(copy.deepcopy(s.outputs))
        outputs = jmap(outputs, deep=False)
        if child.status == SUCCEEDED:
            return TaskResult.ok({"status": child.status}, outputs)
        failed = next((i for i, s in enumerate(child.stages)
                       if s.status in ("TERMINAL", "STOPPED", "CANCELED")), None)
        exception: dict[str, Any] = {"details": {"errors": []}}
        if failed is not None:
            st = child.stages[failed]
            exc = st.context.get("exception") if isinstance(st.context, Mapping) else None
            errors = list(((exc or {}).get("details") or {}).get("errors") or []) \
                if isinstance(exc, Mapping) else []
            exception = {"details": {"errors": errors}, "source": {
                "executionId": child.id, "stageIndex": failed, "stageName": st.name,
                "stageId": st.id}}
        result = TaskResult.fail({"status": child.status}, exception=exception)
        result.outputs = outputs
        if run.executor._failure_status(run.stage) != FAILED_CONTINUE:
            # CancelStage of the halted parent stage cancels the (finished) child too.
            child.canceled = True
            child.canceled_by = PARENT
            run.executor.changed(child, now=True)
        return result

    async def _cancel_child(self, run: StageRun) -> None:
        child = self._child(run)
        if child is None:
            return
        if child.status in COMPLETED:
            if child.status != CANCELED:
                return
        await run.executor.cancel(child, user=PARENT, announce=False)
