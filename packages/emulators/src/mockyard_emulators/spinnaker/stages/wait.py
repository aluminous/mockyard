"""``wait``: one ``wait`` task (``WaitTask``) until ``waitTime`` seconds after the stage
started, or until ``skipRemainingWait`` is set.

Recordings (``stages/wait/``): the context keeps only what was configured (an expression
``waitTime`` stored with its evaluated type: ``${#toInt(...)}`` -> ``2``,
``${parameters.seconds}`` -> ``"2"``), outputs stay ``{}``; a missing ``waitTime`` and ``0``
finish at once; the task runs about every second (``short``: 3 s wait, task 3.18 s), so a
``PATCH /pipelines/{id}/stages/{stageId}`` with ``{"skipRemainingWait": true}`` ends it about a
second later (``skip-remaining-wait``: 1.04 s). Also ``failures/cancel-mid-run`` (canceled
while waiting: task and stage CANCELED) and ``failures/stage-disabled-expression``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.model import Task
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True


class WaitStage(StageType):
    type = "wait"
    task_defs = (TaskDef("wait", "com.netflix.spinnaker.orca.pipeline.tasks.WaitTask"),)
    supported_keys = frozenset({"waitTime", "comments", "notifications", "stageEnabled",
                                "failPipeline", "continuePipeline", "skipWaitText",
                                "skipRemainingWait", "completeOtherBranchesThenFail",
                                "failOnFailedExpressions"})
    task_event_when_sibling_fails = True

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        raw = run.context.get("waitTime")
        try:
            seconds = 0.0 if raw is None or raw == "" else float(raw)
        except (TypeError, ValueError):
            # Jackson cannot map it to WaitStageContext.waitTime (Long): assumed shape.
            return TaskResult.fail(exception={
                "details": {"error": "Unexpected Task Failure",
                            "errors": [f"waitTime is not a number: {raw!r}"]}})
        timing = run.timing
        # The wait is measured from the stage's startTime (the task starts stage_to_task
        # after it).
        started = timing.now() - timing.stage_to_task
        duration = seconds * timing.wait_unit
        while True:
            if _truthy(run.context.get("skipRemainingWait")):
                return TaskResult.ok()
            if timing.now() - started >= duration:
                # WaitTask's backoff is the remaining wait: Orca runs the task again only
                # now, and that run checks the stage timeout (features/timeouts/wait).
                run.check_timeout()
                return TaskResult.ok()
            await run.sleep(timing.wait_poll, rerun=False)

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        return []
