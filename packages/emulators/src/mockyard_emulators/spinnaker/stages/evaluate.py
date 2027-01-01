"""``evaluateVariables``: one ``evaluateVariables`` task (``EvaluateVariablesTask``).

The stage context's ``variables`` were evaluated when the stage started (leave-on-failure);
the task publishes each ``key -> value`` as a stage output, so downstream stages see them as
top-level variables with their types (``expressions/corpus-final.json``, stage "Eval core";
``expr-fail-on-failed``: the task SUCCEEDS and the stage is made TERMINAL afterwards).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.model import Task, jmap
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult


class EvaluateVariablesStage(StageType):
    type = "evaluateVariables"
    task_defs = (TaskDef("evaluateVariables",
                         "com.netflix.spinnaker.orca.pipeline.tasks.EvaluateVariablesTask"),)
    supported_keys = frozenset({"variables", "notifications", "stageEnabled", "failPipeline",
                                "continuePipeline", "completeOtherBranchesThenFail",
                                "failOnFailedExpressions", "comments"})

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        await run.sleep(0.07)
        outputs: dict[str, Any] = {}
        for var in run.context.get("variables") or []:
            if isinstance(var, Mapping) and "key" in var:
                outputs[str(var["key"])] = var.get("value")
        return TaskResult.ok(outputs=jmap(outputs, deep=False))
