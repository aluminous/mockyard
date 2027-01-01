"""``checkPreconditions``: one synthetic stage per precondition, each with one
``checkPrecondition`` task (``stages/check-preconditions/``, Orca ``CheckPreconditionsStage``).

The configured stage (the parent) keeps ``preconditions`` and has no tasks of its own; when it
starts, Orca plans one ``STAGE_BEFORE`` child per entry, named ``Check precondition (<type>)``,
refId ``<parent><n``, running in parallel. A child's context is the parent's context without
``preconditions``, plus the precondition's own keys (``type`` renamed ``preconditionType``) and
``type: checkPreconditions``. The parent's status follows the children (executor
``_determine_status``).

* ``expression`` (``ExpressionPreconditionTask``): evaluates ``${<expression>}`` (the stored
  expression: one written with ``${}`` was already evaluated when the stage started, so it is
  a JSON boolean by then) and passes only if the result's text equals ``true`` ignoring case.
  The text goes to ``context.context.expressionResult``; a failed evaluation leaves the
  expression text (delimiters stripped) and adds its summary and the ``Failed Expression
  Evaluation`` exception. A plain false adds nothing but the result.
* ``stageStatus`` (``StageStatusPreconditionTask``): the first stage named ``stageName`` must
  have status ``stageStatus``; else ``PreconditionFailureException`` / unknown stage
  ``ConfigurationException``, as recorded in ``stage-status``.
* ``clusterSize`` needs Clouddriver's cluster model: refused by the compatibility report.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.expressions import off_loop, precondition_source, reaches_url
from mockyard_emulators.spinnaker.model import Stage, Task, jmap, now_ms
from mockyard_emulators.spinnaker.stages import (
    StageRun,
    StageType,
    SyntheticStage,
    TaskDef,
    TaskResult,
)

TYPE = "checkPreconditions"
TASK_CLASSES = {
    "expression": "com.netflix.spinnaker.orca.pipeline.tasks.ExpressionPreconditionTask",
    "stageStatus": "com.netflix.spinnaker.orca.pipeline.tasks.StageStatusPreconditionTask",
    "clusterSize": "com.netflix.spinnaker.orca.clouddriver.tasks.cluster."
                   "ClusterSizePreconditionTask",
}
SUPPORTED = ("expression", "stageStatus")
EXCEPTION_CLASSES = {
    "PreconditionFailureException": "com.netflix.spinnaker.orca.exceptions."
                                    "PreconditionFailureException",
    "ConfigurationException": "com.netflix.spinnaker.kork.exceptions.ConfigurationException",
}
TASK_SECONDS = 0.15
"""checkPrecondition task duration (110-280 ms recorded; assumed constant)."""


def task_exception(kind: str, message: str) -> dict[str, Any]:
    """An exception thrown by a precondition task, as Orca stores it (``stage-status``)."""
    return {
        "exceptionType": kind,
        "shouldRetry": False,
        "details": {
            "stackTrace": f"{EXCEPTION_CLASSES.get(kind, kind)}: {message}\n\tat "
                          "com.netflix.spinnaker.orca.q.handler.RunTaskHandler.handle"
                          "(RunTaskHandler.kt:143)\n",
            "error": "Unexpected Task Failure",
            "errors": [message],
        },
        "operation": "checkPrecondition",
        "timestamp": now_ms(),
    }


def is_check(context: Mapping[str, Any]) -> bool:
    """A synthetic child (Orca: ``containsKey("preconditionType")``) rather than a parent."""
    return "preconditionType" in context


class CheckPreconditionsStage(StageType):
    type = TYPE
    supported_keys = frozenset({"preconditions", "preconditionType", "context",
                                "notifications", "comments"})

    # -- planning

    def before_stages(self, stage: Stage) -> list[SyntheticStage]:
        if is_check(stage.context):
            return []
        base = {k: v for k, v in stage.context.items()
                if k not in ("preconditions", "expressionEvaluationSummary", "exception")}
        out = []
        for pre in stage.context.get("preconditions") or []:
            if not isinstance(pre, Mapping):
                continue
            ptype = pre.get("type")
            ctx = dict(base)
            ctx.update({k: v for k, v in pre.items() if k != "type"})
            ctx["preconditionType"] = ptype
            ctx["type"] = TYPE
            out.append(SyntheticStage(TYPE, f"Check precondition ({ptype})", ctx))
        return out

    def tasks(self, stage: Stage) -> list[Task]:
        if not is_check(stage.context):
            return []
        ptype = str(stage.context.get("preconditionType"))
        impl = TASK_CLASSES.get(ptype, f"mockyard.unsupported.{ptype}PreconditionTask")
        return [Task("1", "checkPrecondition", impl, stage_start=True, stage_end=True)]

    def task_def(self, task: Task) -> TaskDef:
        return TaskDef(task.name, task.implementing_class)

    # -- running

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        await run.sleep(TASK_SECONDS)
        ptype = run.context.get("preconditionType")
        if ptype == "expression":
            return await self._expression(run)
        if ptype == "stageStatus":
            return self._stage_status(run)
        return TaskResult.fail(exception={"details": {
            "error": "Mockyard: unsupported precondition type",
            "errors": [f"precondition type {ptype!r} is not implemented by the emulator"]}})

    @staticmethod
    async def _expression(run: StageRun) -> TaskResult:
        inner = run.context.get("context")
        inner = dict(inner) if isinstance(inner, Mapping) else {}
        stored = inner.get("expression", "false")
        executor = run.executor
        source = precondition_source(stored)
        if reaches_url(source):  # evaluated in a worker thread: deep copies only
            variables = executor._root_copy(run.execution, run.stage)
            execution, stage = copy.deepcopy(run.execution.to_json()), copy.deepcopy(
                run.stage.to_json())
        else:
            variables = executor.root_variables(run.execution, run.stage)
            execution, stage = run.execution.to_json(), run.stage.to_json()
        result = await off_loop(source, executor.expressions.evaluate_precondition, stored,
                                variables, execution=execution, stage=stage,
                                timing=run.timing)
        text = str(result.value)
        inner["expressionResult"] = text
        context = {"context": jmap(inner, deep=False)}
        passed = text.lower() == "true"
        return TaskResult("SUCCEEDED" if passed else "TERMINAL", context,
                          summary=dict(result.summary) if result.summary else None)

    @staticmethod
    def _stage_status(run: StageRun) -> TaskResult:
        inner = run.context.get("context")
        inner = inner if isinstance(inner, Mapping) else {}
        name = inner.get("stageName")
        asserted = inner.get("stageStatus")
        found = next((s for s in run.execution.stages if s.name == name), None)
        if found is None:
            return TaskResult.fail(exception=task_exception(
                "ConfigurationException",
                f"Failed to find stage {name} in execution. Please specify a valid stage "
                "name"))
        if found.status != asserted:
            return TaskResult.fail(exception=task_exception(
                "PreconditionFailureException",
                f"The status of stage {name} was asserted to be {asserted}, but was actually "
                f"{found.status}"))
        return TaskResult.ok()

    # -- compatibility report

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        pres = stage.get("preconditions")
        if is_check(stage):
            pres = [{"type": stage.get("preconditionType")}]
        if not isinstance(pres, list):
            return ["checkPreconditions.preconditions must be a list"]
        for i, pre in enumerate(pres):
            ptype = pre.get("type") if isinstance(pre, Mapping) else None
            if ptype == "clusterSize":
                problems.append(f"preconditions[{i}]: type 'clusterSize' is not supported "
                                "(needs Clouddriver's cluster and server-group model)")
            elif ptype not in SUPPORTED:
                problems.append(f"preconditions[{i}]: type {ptype!r} is not supported "
                                f"(supported: {', '.join(SUPPORTED)})")
        return problems

    def implicit_expressions(self, stage: Mapping[str, Any]) -> list[str]:
        out = []
        for pre in stage.get("preconditions") or []:
            if not isinstance(pre, Mapping) or pre.get("type") != "expression":
                continue
            ctx = pre.get("context") if isinstance(pre.get("context"), Mapping) else {}
            expr = ctx.get("expression", "false")
            if isinstance(expr, str) and "${" in expr:
                continue  # evaluated as written; the report finds it already
            out.append("${" + (expr if isinstance(expr, str) else str(expr).lower()) + "}")
        return out
