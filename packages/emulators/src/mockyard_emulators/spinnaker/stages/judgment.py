"""``manualJudgment``: one ``waitForJudgment`` task (``WaitForManualJudgmentTask``) that runs
until someone answers through ``PATCH /pipelines/{id}/stages/{stageId}``.

Recordings (``stages/manual-judgment/``): while waiting the stage and its task are RUNNING
and the context is the configured one (``instructions`` evaluated); Echo has only the
stage/task starting events. ``{"judgmentStatus": "continue", "judgmentInput": "approve"}`` ->
task and stage SUCCEEDED (``continue``: 0.6 s after the PATCH); ``stop`` -> TERMINAL, or
STOPPED with ``failPipeline: false`` (execution SUCCEEDED, downstream not run). The PATCH
adds ``lastModifiedBy`` and ``lastModified``; ``judgmentInput`` is read later by
``#judgment('<stage name>')`` (``continue-no-inputs``: without it the call fails). Cancel
while waiting -> stage and task CANCELED.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.model import Stage, Task
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult

POLL = 15.0
"""``WaitForManualJudgmentTask`` backoff (Orca 2.19 source: 15 s). A PATCH reschedules the
task, so an answer is seen at once; the poll only matters for answers written otherwise."""
REACT = 0.3
"""PATCH -> task end (0.16-0.75 s recorded)."""


def judgment_status(context: Mapping[str, Any]) -> str:
    return str(context.get("judgmentStatus") or "").lower()


class ManualJudgmentStage(StageType):
    type = "manualJudgment"
    task_defs = (TaskDef("waitForJudgment",
                         "com.netflix.spinnaker.orca.echo.pipeline.ManualJudgmentStage."
                         "WaitForManualJudgmentTask"),)
    supported_keys = frozenset({"instructions", "judgmentInputs", "judgmentStatus",
                                "judgmentInput", "lastModifiedBy",
                                "propagateAuthenticationContext", "notifications",
                                "selectedStageRoles", "requiredJudgmentRoles",
                                "sendNotifications", "stageEnabled",
                                "failPipeline", "continuePipeline",
                                "completeOtherBranchesThenFail", "failOnFailedExpressions",
                                "comments"})
    task_event_when_sibling_fails = True

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        # The task's first run writes back its notification state: ``notifications: []``
        # appears after task:starting when none were configured (continue-no-inputs).
        if "notifications" not in run.context:
            run.update({"notifications": []})
        from mockyard_emulators.spinnaker.auth import judgment_authorized

        while True:
            status = judgment_status(run.context)
            if status in ("continue", "stop") and not judgment_authorized(
                    run.services.emulator, run.execution, run.stage, run.context):
                run.update({"judgmentStatus": ""})
                status = ""
            if status == "continue":
                return TaskResult.ok()
            if status == "stop":
                return TaskResult.fail()
            if await run.wait_update(POLL):
                await run.sleep(REACT)

    def on_update(self, run: StageRun | None, stage: Stage, values: Mapping[str, Any]
                  ) -> None:
        if run is not None:
            run.notify_update()
