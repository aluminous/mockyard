"""Orca's execution objects as SpEL sees them, and the root object Orca evaluates against.

Expressions reach the execution through Java beans, not maps: ``execution`` is a
``PipelineExecutionImpl``, ``#stage(...)`` returns a ``StageExecutionImpl``, and
``execution.trigger`` a ``Trigger``. Only getters whose return type kork allows can be read
(``PipelineExpressionEvaluator.extraAllowedReturnTypes`` + ``ExpressionsSupport``), so for
example ``execution.type`` (``ExecutionType``) fails while ``execution.status``
(``ExecutionStatus``) works. ``build_variables`` mirrors ``ContextParameterProcessor``
``buildExecutionContext`` + ``precomputeValues`` and the ``StageContext`` fallback to ancestor
stage outputs.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from mockyard_emulators.spinnaker.spel.javatypes import (
    Bean,
    EmptyMap,
    JHashMap,
    JLong,
    execution_status,
)

EXECUTION_CLASS = "com.netflix.spinnaker.orca.pipeline.model.PipelineExecutionImpl"
STAGE_CLASS = "com.netflix.spinnaker.orca.pipeline.model.StageExecutionImpl"
TASK_CLASS = "com.netflix.spinnaker.orca.pipeline.model.TaskExecutionImpl"
TRIGGER_CLASS = "com.netflix.spinnaker.orca.pipeline.model.DefaultTrigger"
AUTH_CLASS = (
    "com.netflix.spinnaker.orca.api.pipeline.models.PipelineExecution$AuthenticationDetails"
)
PAUSED_CLASS = "com.netflix.spinnaker.orca.api.pipeline.models.PipelineExecution$PausedDetails"
ARTIFACT_CLASS = "com.netflix.spinnaker.kork.artifacts.model.Artifact"

_EXECUTION_TYPE = "com.netflix.spinnaker.orca.api.pipeline.models.ExecutionType"
_PIPELINE_SOURCE = "com.netflix.spinnaker.orca.api.pipeline.models.PipelineExecution$PipelineSource"
_SYNTHETIC_OWNER = "com.netflix.spinnaker.orca.api.pipeline.SyntheticStageOwner"
_LAST_MODIFIED = "com.netflix.spinnaker.orca.api.pipeline.models.StageExecution$LastModifiedDetails"
_OPTIONAL = "java.util.Optional"

#: DefaultTrigger getters (trigger keys outside this set are Jackson "any" properties).
_DEFAULT_TRIGGER_GETTERS = (
    "type",
    "correlationId",
    "user",
    "parameters",
    "artifacts",
    "notifications",
    "rebake",
    "dryRun",
    "strategy",
    "resolvedExpectedArtifacts",
    "expectedArtifacts",
    "other",
)
_TRIGGER_DEFAULTS: dict[str, Any] = {
    "parameters": {},
    "artifacts": [],
    "notifications": [],
    "rebake": False,
    "dryRun": False,
    "strategy": False,
    "resolvedExpectedArtifacts": [],
    "expectedArtifacts": [],
}


def _long(v: Any) -> Any:
    return None if v is None else JLong(int(v))


def _getter(d: Mapping[str, Any], key: str, default: Any = None) -> Callable[[], Any]:
    return lambda: d.get(key, default)


def trigger_bean(trigger: Mapping[str, Any] | None) -> Bean | None:
    if trigger is None:
        return None
    t = trigger
    getters: dict[str, Callable[[], Any]] = {}
    if t.get("type") in (None, "manual"):
        names = _DEFAULT_TRIGGER_GETTERS
    else:
        names = tuple(dict.fromkeys((*_DEFAULT_TRIGGER_GETTERS, *t.keys())))
    for name in names:
        if name == "other":
            extra = {k: v for k, v in t.items() if k not in _DEFAULT_TRIGGER_GETTERS}
            getters[name] = lambda extra=extra: extra
        else:
            getters[name] = _getter(t, name, copy.deepcopy(_TRIGGER_DEFAULTS.get(name)))
    return Bean(TRIGGER_CLASS, getters, plain=lambda: dict(t), source=t)


def _simple_bean(cls: str, d: Mapping[str, Any] | None) -> Bean | None:
    if d is None:
        return None
    return Bean(cls, {k: _getter(d, k) for k in d}, plain=lambda: dict(d), source=d)


def artifact_bean(d: Mapping[str, Any] | None) -> Bean | None:
    if d is None:
        return None
    fields = (
        "type",
        "customKind",
        "name",
        "version",
        "location",
        "reference",
        "metadata",
        "artifactAccount",
        "provenance",
        "uuid",
    )
    return Bean(ARTIFACT_CLASS, {k: _getter(d, k) for k in fields}, plain=lambda: dict(d), source=d)


class ExecutionView:
    """Builds and caches the beans for one execution dict (stable identities)."""

    def __init__(self, execution: Mapping[str, Any]) -> None:
        self.execution = execution
        self._stage_beans: dict[int, Bean] = {}
        self.bean = self._build()

    def stage_bean(self, stage: Mapping[str, Any]) -> Bean:
        key = id(stage)
        bean = self._stage_beans.get(key)
        if bean is None:
            bean = _stage_bean(stage, self)
            self._stage_beans[key] = bean
        return bean

    def stages(self) -> list[Bean]:
        return [self.stage_bean(s) for s in self.execution.get("stages") or []]

    def _context(self) -> JHashMap:
        merged = JHashMap()
        for s in self.execution.get("stages") or []:
            for k, v in (s.get("outputs") or {}).items():
                if k in merged and isinstance(merged[k], list) and isinstance(v, list):
                    merged[k] = list(dict.fromkeys(_freeze_list(merged[k] + v)))
                else:
                    merged[k] = v
        return merged

    def _build(self) -> Bean:
        e = self.execution
        trig = trigger_bean(e.get("trigger") or {})
        getters: dict[str, Callable[[], Any]] = {
            "id": _getter(e, "id"),
            "application": _getter(e, "application"),
            "name": _getter(e, "name"),
            "buildTime": lambda: _long(e.get("buildTime")),
            "canceled": lambda: bool(e.get("canceled", False)),
            "canceledBy": _getter(e, "canceledBy"),
            "cancellationReason": _getter(e, "cancellationReason"),
            "limitConcurrent": lambda: bool(e.get("limitConcurrent", False)),
            "keepWaitingPipelines": lambda: bool(e.get("keepWaitingPipelines", False)),
            "context": self._context,
            "stages": self.stages,
            "startTime": lambda: _long(e.get("startTime")),
            "endTime": lambda: _long(e.get("endTime")),
            "startTimeExpiry": lambda: _long(e.get("startTimeExpiry")),
            "status": lambda: execution_status(e.get("status", "NOT_STARTED")),
            "authentication": lambda: _simple_bean(AUTH_CLASS, e.get("authentication")),
            "paused": lambda: _simple_bean(PAUSED_CLASS, e.get("paused")),
            "origin": _getter(e, "origin"),
            "trigger": lambda: trig,
            "description": _getter(e, "description"),
            "pipelineConfigId": _getter(e, "pipelineConfigId"),
            "notifications": _getter(e, "notifications", []),
            "initialConfig": _getter(e, "initialConfig", {}),
            "systemNotifications": _getter(e, "systemNotifications", []),
            "spelEvaluator": _getter(e, "spelEvaluator"),
            "templateVariables": _getter(e, "templateVariables"),
            "partition": _getter(e, "partition"),
        }
        rejected = {"type": _EXECUTION_TYPE, "source": _PIPELINE_SOURCE}
        return Bean(EXECUTION_CLASS, getters, rejected, plain=lambda: dict(e), source=self)


def _freeze_list(items: list[Any]) -> list[Any]:
    out = []
    seen: list[Any] = []
    for i in items:
        if i not in seen:
            seen.append(i)
            out.append(i)
    return out


def _stage_bean(s: Mapping[str, Any], view: ExecutionView) -> Bean:
    def tasks() -> list[Bean]:
        return [
            Bean(
                TASK_CLASS,
                {
                    "id": _getter(t, "id"),
                    "name": _getter(t, "name"),
                    "implementingClass": _getter(t, "implementingClass"),
                    "startTime": lambda t=t: _long(t.get("startTime")),
                    "endTime": lambda t=t: _long(t.get("endTime")),
                    "status": lambda t=t: execution_status(t.get("status", "NOT_STARTED")),
                    "stageStart": lambda t=t: bool(t.get("stageStart", False)),
                    "stageEnd": lambda t=t: bool(t.get("stageEnd", False)),
                    "loopStart": lambda t=t: bool(t.get("loopStart", False)),
                    "loopEnd": lambda t=t: bool(t.get("loopEnd", False)),
                    "taskExceptionDetails": _getter(t, "taskExceptionDetails", {}),
                },
                plain=lambda t=t: dict(t),
                source=t,
            )
            for t in s.get("tasks") or []
        ]

    def parent() -> Bean | None:
        pid = s.get("parentStageId")
        for other in view.execution.get("stages") or []:
            if pid is not None and other.get("id") == pid:
                return view.stage_bean(other)
        return None

    status = lambda: execution_status(s.get("status", "NOT_STARTED"))  # noqa: E731
    getters: dict[str, Callable[[], Any]] = {
        "id": _getter(s, "id"),
        "refId": _getter(s, "refId"),
        "type": _getter(s, "type"),
        "name": _getter(s, "name"),
        "execution": lambda: view.bean,
        "startTime": lambda: _long(s.get("startTime")),
        "endTime": lambda: _long(s.get("endTime")),
        "startTimeExpiry": lambda: _long(s.get("startTimeExpiry")),
        "status": status,
        "context": lambda: s.setdefault("context", {}) if isinstance(s, dict) else s["context"],
        "outputs": lambda: s.setdefault("outputs", {}) if isinstance(s, dict) else s["outputs"],
        "tasks": tasks,
        "parentStageId": _getter(s, "parentStageId"),
        "requisiteStageRefIds": _getter(s, "requisiteStageRefIds", []),
        "scheduledTime": lambda: _long(s.get("scheduledTime")),
        "parent": parent,
        "allowSiblingStagesToContinueOnFailure": lambda: bool(
            (s.get("context") or {}).get("allowSiblingStagesToContinueOnFailure", False)
        ),
        "continuePipelineOnFailure": lambda: bool(
            (s.get("context") or {}).get("continuePipeline", False)
        ),
        "join": lambda: len(s.get("requisiteStageRefIds") or []) > 1,
        "hasSucceeded": lambda: status().name in ("SUCCEEDED", "FAILED_CONTINUE", "SKIPPED"),
        "hasFailed": lambda: status().name == "TERMINAL",
    }
    rejected = {
        "syntheticStageOwner": _SYNTHETIC_OWNER,
        "lastModified": _LAST_MODIFIED,
        "parentWithTimeout": _OPTIONAL,
        "timeout": _OPTIONAL,
    }
    return Bean(STAGE_CLASS, getters, rejected, plain=lambda: dict(s), source=s)


def execution_bean(execution: Mapping[str, Any] | Bean | ExecutionView) -> Bean:
    """The ``PipelineExecutionImpl`` bean for an Orca-shaped execution dict."""
    if isinstance(execution, Bean):
        return execution
    if isinstance(execution, ExecutionView):
        return execution.bean
    return ExecutionView(execution).bean


def view_of(execution_bean_: Bean) -> ExecutionView:
    view = execution_bean_.source
    assert isinstance(view, ExecutionView)
    return view


# --------------------------------------------------------------------- the root object


class StageContext(dict):
    """Orca's ``StageContext``: a map whose ``get`` falls back to ancestor stages' outputs.

    ``key in ctx`` sees only the map itself (``ForwardingMap.containsKey``), like Java.
    """

    java_class = "com.netflix.spinnaker.orca.pipeline.model.StageContext"

    def __init__(self, data: Mapping[str, Any], ancestors_outputs: list[Mapping[str, Any]]):
        super().__init__(data)
        self._ancestors = ancestors_outputs

    def get(self, key: Any, default: Any = None) -> Any:
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        for outputs in self._ancestors:
            if key in outputs:
                return outputs[key]
        return default


def ancestors(execution: Mapping[str, Any], stage: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """``StageExecutionImpl.ancestors()``: the stage itself, then upstream stages."""
    stages = list(execution.get("stages") or [])
    out: list[Mapping[str, Any]] = [stage]
    visited: set[Any] = set()

    def impl(st: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        visited.add(st.get("refId"))
        req = st.get("requisiteStageRefIds") or []
        if req:
            previous = [
                s for s in stages if s.get("refId") in req and s.get("refId") not in visited
            ]
            prev_ids = {s.get("id") for s in previous}
            synthetic = [s for s in stages if s.get("parentStageId") in prev_ids]
            result = [*previous, *synthetic]
            for p in previous:
                result.extend(impl(p))
            return result
        pid = st.get("parentStageId")
        if pid is not None and pid not in visited:
            result = []
            if st.get("syntheticStageOwner") == "STAGE_AFTER":
                result.extend(
                    s
                    for s in stages
                    if s.get("parentStageId") == pid
                    and s.get("syntheticStageOwner") == "STAGE_BEFORE"
                )
            for s in stages:
                if s.get("id") == pid:
                    result.append(s)
                    result.extend(impl(s))
                    break
            return result
        return []

    out.extend(impl(stage))
    return out


def _scm_info(context: Mapping[str, Any], trigger: Mapping[str, Any] | None) -> Any:
    scm = context.get("scmInfo")
    if scm is None and trigger is not None and trigger.get("type") in ("jenkins", "concourse"):
        build_info = trigger.get("buildInfo") or {}
        scm = build_info.get("scm") if isinstance(build_info, Mapping) else None
        if scm is None:
            scm = []
    if isinstance(scm, list) and len(scm) >= 2:
        for s in scm:
            if isinstance(s, Mapping) and s.get("branch") not in ("master", "develop"):
                return s
        return scm[0]
    if isinstance(scm, list) and scm:
        return scm[0]
    return None


def build_variables(
    execution: Mapping[str, Any] | ExecutionView,
    stage: Mapping[str, Any] | None,
    *,
    parameters: Mapping[str, Any] | None = None,
    include_template_variables: bool | None = None,
) -> dict[str, Any]:
    """The SpEL root Orca builds for a stage of a PIPELINE execution.

    Stage context keys, ``execution`` (bean), ``trigger`` (the trigger as a map),
    ``parameters`` (trigger parameters, else the stage's own ``parameters`` key, else an
    immutable empty map), ``scmInfo``; for SpEL v4 executions also ``templateVariables``.
    Unknown names fall back to the outputs of the stage itself and its ancestors.

    ``parameters`` lets the caller pass one live dict per execution: an assignment such as
    ``${parameters.x = 'y'}`` mutates it (Orca mutated its in-memory ``Trigger``; the stored
    execution JSON kept the old value).
    """
    view = execution if isinstance(execution, ExecutionView) else ExecutionView(execution)
    ex = view.execution
    stage_ctx: Mapping[str, Any] = (stage or {}).get("context") or {}
    data: dict[str, Any] = dict(stage_ctx)
    trigger = ex.get("trigger")
    data["execution"] = view.bean
    data["trigger"] = dict(trigger) if trigger is not None else None
    if include_template_variables is None:
        include_template_variables = str(ex.get("spelEvaluator") or "").lower() == "v4"
    if include_template_variables and ex.get("templateVariables"):
        data["templateVariables"] = ex.get("templateVariables")
    trig_params = (
        parameters if parameters is not None else (dict((trigger or {}).get("parameters") or {}))
    )
    if trig_params:
        data["parameters"] = trig_params
    elif "parameters" not in data:
        data["parameters"] = EmptyMap()
    data["scmInfo"] = _scm_info(data, trigger)
    outputs = [s.get("outputs") or {} for s in ancestors(ex, stage)] if stage is not None else []
    return StageContext(data, outputs)


def plan_variables(template_variables: Mapping[str, Any] | None) -> dict[str, Any]:
    """The root ``V2Util.planPipeline`` evaluates a templated pipeline against."""
    return {
        "trigger": None,
        "templateVariables": template_variables if template_variables is not None else EmptyMap(),
        "parameters": EmptyMap(),
        "scmInfo": None,
    }
