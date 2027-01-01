"""Stage types: one small class per Spinnaker stage type, registered by ``type``.

A stage type declares its task list (names and Orca implementing classes, as the
recordings show them) and runs each task with real side effects through :class:`StageRun`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mockyard_emulators.spinnaker.model import (
    RUNNING,
    SUCCEEDED,
    TERMINAL,
    Execution,
    Stage,
    Task,
    jmap,
)

if TYPE_CHECKING:
    from mockyard_emulators.spinnaker.executor import Executor


class Canceled(Exception):
    """The stage was canceled while a task waited (raised out of :meth:`StageRun.sleep`)."""


class TimedOut(Exception):
    """The task ran again (its backoff ended) after its timeout: Orca's
    ``RunTaskHandler.checkForTimeout`` (raised out of :meth:`StageRun.sleep`)."""


@dataclass
class TaskResult:
    status: str
    """``SUCCEEDED``, ``TERMINAL`` or ``RUNNING`` (run the task again after ``retry_after``)."""
    context: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    exception: dict[str, Any] | None = None
    retry_after: float | None = None
    """Emulated seconds before the next run of a RUNNING task."""
    summary: dict[str, Any] | None = None
    """An ``expressionEvaluationSummary`` the task itself produced (an expression it
    evaluated, e.g. ``ExpressionPreconditionTask``): stored with the ``Failed Expression
    Evaluation`` exception and kept through the later evaluation passes."""

    @classmethod
    def ok(cls, context: Mapping[str, Any] | None = None,
           outputs: Mapping[str, Any] | None = None) -> TaskResult:
        return cls(SUCCEEDED, dict(context or {}), dict(outputs or {}))

    @classmethod
    def fail(cls, context: Mapping[str, Any] | None = None,
             exception: Mapping[str, Any] | None = None) -> TaskResult:
        return cls(TERMINAL, dict(context or {}), {}, dict(exception) if exception else None)

    @classmethod
    def again(cls, after: float, context: Mapping[str, Any] | None = None) -> TaskResult:
        return cls(RUNNING, dict(context or {}), retry_after=after)


@dataclass(frozen=True)
class SyntheticStage:
    """A stage a stage type plans around itself (Orca ``StageDefinitionBuilder``
    ``beforeStages``): ``refId`` becomes ``<parent><n`` (before) or ``<parent>>n`` (after),
    ``parentStageId`` the parent's id. ``after`` lists indexes (into the same list) of the
    synthetic stages this one runs after; empty: in parallel with its siblings."""

    type: str
    name: str
    context: dict[str, Any]
    owner: str = "STAGE_BEFORE"
    after: tuple[int, ...] = ()


@dataclass(frozen=True)
class TaskDef:
    name: str
    implementing_class: str
    timeout: float | str | None = None
    """Emulated seconds (or the name of a :class:`Timing` field); the task fails with
    Orca's TimeoutException past it (the executor checks it, ``RunTaskHandler``)."""
    overridable: bool = False
    """An ``OverridableTimeoutRetryableTask``: a ``stageTimeoutMs`` replaces ``timeout``."""


class StageRun:
    """What a stage type sees while one of its tasks runs."""

    def __init__(self, executor: Executor, execution: Execution, stage: Stage) -> None:
        self.executor = executor
        self.execution = execution
        self.stage = stage
        self.interruptible = True
        """False while blocked in a synchronous call (a canceled stage then stays RUNNING)."""
        self._cancel = asyncio.Event()
        self._updated = asyncio.Event()
        self.deadline: float | None = None
        """The running task's timeout (emulated seconds), set by the executor."""

    @property
    def context(self) -> dict[str, Any]:
        return self.stage.context

    @property
    def timing(self) -> Any:
        return self.executor.timing

    @property
    def services(self) -> Any:
        return self.executor.services

    def cancel(self) -> None:
        self._cancel.set()

    def check_timeout(self) -> None:
        """The task runs again now: past its deadline it times out (Orca checks before
        each execution of a task, never in between)."""
        if self.deadline is not None and self.timing.now() > self.deadline:
            raise TimedOut()

    @property
    def canceled(self) -> bool:
        return self._cancel.is_set()

    async def sleep(self, seconds: float, *, rerun: bool = True) -> None:
        """Sleep ``seconds`` emulated (scaled) seconds; raises :class:`Canceled`. A sleep is
        a task's backoff: afterwards the task "runs again" and its timeout is checked
        (:class:`TimedOut`) unless ``rerun`` is false (a sleep Orca has no counterpart for,
        e.g. the wait stage's one-second skip checks)."""
        if self.canceled:
            raise Canceled()
        sleeper = asyncio.ensure_future(self.timing.sleep(seconds))
        waiter = asyncio.ensure_future(self._cancel.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (sleeper, waiter):
                if not t.done():
                    t.cancel()
        if self.canceled:
            raise Canceled()
        if rerun:
            self.check_timeout()

    def notify_update(self) -> None:
        """The stage context was changed from outside (``PATCH .../stages/{stageId}``)."""
        self._updated.set()

    async def wait_update(self, seconds: float) -> bool:
        """Sleep up to ``seconds`` emulated seconds or until :meth:`notify_update`; True if
        an update arrived. Raises :class:`Canceled`."""
        if self.canceled:
            raise Canceled()
        if self._updated.is_set():
            self._updated.clear()
            return True
        sleeper = asyncio.ensure_future(self.timing.sleep(seconds))
        waiters = {sleeper, asyncio.ensure_future(self._cancel.wait()),
                   asyncio.ensure_future(self._updated.wait())}
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waiters:
                if not t.done():
                    t.cancel()
        if self.canceled:
            raise Canceled()
        if self._updated.is_set():
            self._updated.clear()
            return True
        self.check_timeout()
        return False

    def update(self, values: Mapping[str, Any]) -> None:
        """Merge ``values`` into the stage context (kept in Java HashMap order)."""
        merged = dict(self.stage.context)
        merged.update(values)
        self.stage.context = jmap(merged, deep=False)
        self.executor.changed(self.execution)


class StageType:
    """Base class. Subclasses set ``type`` and ``task_defs`` and implement ``run_task``."""

    type: str = ""
    task_defs: tuple[TaskDef, ...] = ()
    supported_keys: frozenset[str] | None = None
    """Context keys this implementation understands (None: do not check)."""
    task_event_when_sibling_fails: bool = False
    """When a parallel branch fails the pipeline and this stage is canceled, Orca also emits
    ``orca:task:failed`` for its running task (a ``wait``: stages/check-preconditions/
    parallel-branch-fail-default) or only ``orca:stage:failed`` (a deploy in the middle of
    a Clouddriver call: variants/skip-expression-evaluation)."""

    def before_stages(self, stage: Stage) -> list[SyntheticStage]:
        """Synthetic stages to run before this stage's own tasks (planned when it starts,
        from its evaluated context). The stage's status then follows theirs."""
        return []

    def on_update(self, run: StageRun | None, stage: Stage, values: Mapping[str, Any]
                  ) -> None:
        """Called after ``PATCH /pipelines/{id}/stages/{stageId}`` merged ``values`` into
        the context (``run`` is None when the stage is not running)."""
        return None

    def planning_error(self, stage: Stage) -> dict[str, Any] | None:
        """An exception (Orca's ``exceptionDetails`` shape) that real Orca raises while
        planning this stage, before any task: the stage then fails at start."""
        return None

    def predicted_failures(self, stage: Mapping[str, Any]) -> list[str]:
        """For the compatibility report: configurations real Spinnaker 1.25.4 accepts but
        fails at runtime (the emulator fails them the same way)."""
        return []

    def implicit_expressions(self, stage: Mapping[str, Any]) -> list[str]:
        """Expressions the stage evaluates that are not written as ``${...}`` in its
        configuration (``checkPreconditions`` wraps its expression text), for the
        compatibility report."""
        return []

    def tasks(self, stage: Stage) -> list[Task]:
        n = len(self.task_defs)
        return [Task(str(i + 1), d.name, d.implementing_class, stage_start=i == 0,
                     stage_end=i == n - 1) for i, d in enumerate(self.task_defs)]

    def task_def(self, task: Task) -> TaskDef:
        return self.task_defs[int(task.id) - 1]

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        raise NotImplementedError

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        """Reasons this stage configuration is outside what the emulator supports."""
        return []


class StageRegistry:
    def __init__(self) -> None:
        self._types: dict[str, StageType] = {}
        self._overrides: dict[tuple[str, str, str], StageType] = {}

    def register(self, stage: StageType) -> None:
        if not stage.type:
            raise ValueError(f"{type(stage).__name__} has no type")
        self._types[stage.type] = stage

    def override(self, application: str, pipeline: str, stage_name: str,
                 stage: StageType) -> None:
        self._overrides[(application, pipeline, stage_name)] = stage

    def get(self, type_: str) -> StageType | None:
        return self._types.get(type_)

    def for_stage(self, execution: Execution, stage: Stage) -> StageType | None:
        for key in ((execution.application, execution.name, stage.name),
                    ("*", execution.name, stage.name), ("*", "*", stage.name)):
            if key in self._overrides:
                return self._overrides[key]
        return self._types.get(stage.type)

    def has_override(self, application: str, pipeline: str, stage_name: str) -> bool:
        return any(k in self._overrides for k in ((application, pipeline, stage_name),
                                                   ("*", pipeline, stage_name),
                                                   ("*", "*", stage_name)))

    def types(self) -> list[str]:
        return sorted(self._types)


def builtin_registry() -> StageRegistry:
    from mockyard_emulators.spinnaker.stages.bake import BakeManifestStage
    from mockyard_emulators.spinnaker.stages.deploy import DeployManifestStage
    from mockyard_emulators.spinnaker.stages.evaluate import EvaluateVariablesStage
    from mockyard_emulators.spinnaker.stages.judgment import ManualJudgmentStage
    from mockyard_emulators.spinnaker.stages.manifest_ops import (
        DeleteManifestStage,
        FindArtifactsFromResourceStage,
        PatchManifestStage,
    )
    from mockyard_emulators.spinnaker.stages.pipeline import PipelineStage
    from mockyard_emulators.spinnaker.stages.preconditions import CheckPreconditionsStage
    from mockyard_emulators.spinnaker.stages.run_job import RunJobManifestStage, RunJobStage
    from mockyard_emulators.spinnaker.stages.wait import WaitStage
    from mockyard_emulators.spinnaker.stages.webhook import WebhookStage

    reg = StageRegistry()
    for stage in (WebhookStage(), DeployManifestStage(), EvaluateVariablesStage(), WaitStage(),
                  CheckPreconditionsStage(), ManualJudgmentStage(), PatchManifestStage(),
                  DeleteManifestStage(), FindArtifactsFromResourceStage(), PipelineStage(),
                  BakeManifestStage(), RunJobStage(), RunJobManifestStage()):
        reg.register(stage)
    return reg


__all__ = ["Canceled", "StageRegistry", "StageRun", "StageType", "SyntheticStage", "TaskDef",
           "TaskResult", "TimedOut", "builtin_registry"]
