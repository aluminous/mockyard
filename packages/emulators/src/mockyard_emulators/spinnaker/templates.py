"""v2 pipeline template planning: template + templated pipeline config -> pipeline.

What the recordings show (``gate-api/33-plan.json``, ``34``, ``35``, ``expressions/07``,
``expressions/expr-template-final.json``):

* only ``templateVariables`` are substituted at plan time, keeping types for whole-string
  expressions (int/object/list template variables stay typed at runtime);
* declared variables take the config's value, else ``defaultValue``; a declared variable with
  neither fails the plan (``Missing variable values for: manifestRef``);
* an expression naming an undeclared template variable fails ``/plan`` but not a trigger
  (the expression is left in place and fails at runtime, ``templateVariables`` being null);
* every planned stage gets ``notifications: []``; the template's ``parameterConfig`` entries
  get ``inherited: true``; the plan has ``id`` (``"unknown"`` when unsaved), ``source`` and
  ``templateVariables`` (with defaults);
* the planned stage list follows the graph: a stage after those it requires, siblings in Java
  HashMap order of their ``refId``s (``stages/composite/success/01-plan.json``); an execution
  of a templated pipeline lists its stages by ``refId`` (``reference/run1-final``:
  ``deployA, deployB, webhook``; ``expr-template``: ``hook, tv``).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mockyard_emulators.spinnaker.expressions import Expressions
from mockyard_emulators.spinnaker.model import java_bool, java_hash_order, jmap

TEMPLATE_NAME = re.compile(r"^[a-zA-z0-9-&\s]+$")
"""``SaveV2PipelineTemplateTask.validate`` (the ``A-z`` range is upstream's, kept)."""



class PlanError(Exception):
    """A planning failure: ``kind`` is ``missing_variables``, ``unknown_template`` or
    ``undeclared_variables``; ``names`` the variables involved."""

    def __init__(self, kind: str, message: str, names: list[str] | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.names = names or []


def is_templated(config: Mapping[str, Any]) -> bool:
    return config.get("type") == "templatedPipeline" or (
        config.get("schema") == "v2" and isinstance(config.get("template"), Mapping))


def template_reference(config: Mapping[str, Any]) -> tuple[str, str | None]:
    """``spinnaker://golden-reference`` -> ``("golden-reference", None)``; a ``:tag`` suffix
    selects a tagged version (assumed syntax; tags are recorded only on the Gate API)."""
    ref = str((config.get("template") or {}).get("reference") or "")
    ref = ref.removeprefix("spinnaker://")
    tid, sep, tag = ref.partition(":")
    return tid, (tag if sep else None)


def template_variables(template: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    """Declared variables -> value (config value, else default). Raises ``PlanError`` for
    declared variables without either."""
    given = dict(config.get("variables") or {})
    out: dict[str, Any] = {}
    missing = []
    for var in template.get("variables") or []:
        name = str(var.get("name"))
        if name in given:
            out[name] = given[name]
        elif "defaultValue" in var:
            out[name] = copy.deepcopy(var["defaultValue"])
        else:
            missing.append(name)
    if missing:
        raise PlanError("missing_variables",
                        "Missing variable values for: " + ", ".join(missing), missing)
    return out


def _concurrency(tpipe: Mapping[str, Any], config: Mapping[str, Any], key: str,
                 default: bool) -> bool:
    """``V2SchemaExecutionGenerator.generate`` (orca-pipelinetemplate 2.19.0): the
    template's ``pipeline`` value when it has the key, else the templated config's
    (``TemplatedPipelineRequest``: ``limitConcurrent = true``, ``keepWaitingPipelines =
    false`` when the config omits them). So an absent ``limitConcurrent`` means *true* for
    a templated pipeline and false for a plain one (``ExecutionLauncher.getBoolean``)."""
    if key in tpipe:
        return java_bool(tpipe[key])
    return java_bool(config[key]) if key in config else default


@dataclass
class Plan:
    pipeline: dict[str, Any]
    template_variables: dict[str, Any]
    summary: dict[str, Any]


def plan(template: Mapping[str, Any], config: Mapping[str, Any], expressions: Expressions,
         *, strict: bool = False) -> Plan:
    """Merge ``template`` and ``config`` into a runnable pipeline. ``strict`` (the ``/plan``
    endpoint) also rejects expressions naming undeclared template variables."""
    tvars = template_variables(template, config)
    tpipe = copy.deepcopy(dict(template.get("pipeline") or {}))
    stages = []
    for raw in tpipe.get("stages") or []:
        stage = dict(raw)
        stage.setdefault("notifications", [])
        stages.append(stage)
    planned = expressions.plan(stages, tvars)
    if strict and planned.missing:
        raise PlanError("undeclared_variables",
                        "Missing template variable values for the following variables: %s",
                        planned.missing)
    substituted = planned.value
    for st in substituted:
        # V2 stages hold requisiteStageRefIds in a HashSet (check-preconditions/
        # template-gated-pass: plan and execution list ["deployB", "deployA"] for a
        # template giving ["deployA", "deployB"]).
        if isinstance(st.get("requisiteStageRefIds"), list):
            st["requisiteStageRefIds"] = java_hash_order(
                [str(r) for r in st["requisiteStageRefIds"]])
    by_ref = {str(s.get("refId")): jmap(s) for s in substituted}
    ordered: list[dict[str, Any]] = []
    left = java_hash_order(list(by_ref))
    while left:
        ready = [r for r in left if not set(by_ref[r].get("requisiteStageRefIds") or ())
                 & set(left)] or left  # a cycle: as they come
        ordered += [by_ref[r] for r in ready]
        left = [r for r in left if r not in ready]
    params = []
    for p in tpipe.get("parameterConfig") or []:
        entry = dict(p)
        entry["inherited"] = True
        params.append(jmap(entry))
    params += [jmap(dict(p)) for p in config.get("parameterConfig") or []]
    pipeline = {
        "keepWaitingPipelines": _concurrency(tpipe, config, "keepWaitingPipelines", False),
        "limitConcurrent": _concurrency(tpipe, config, "limitConcurrent", True),
        "application": config.get("application"),
        "parameterConfig": params,
        "stages": ordered,
        "name": config.get("name"),
        "id": config.get("id") or "unknown",
        "source": {"type": "templatedPipeline", "version": "v2"},
        "triggers": list(tpipe.get("triggers") or []) + list(config.get("triggers") or []),
        "notifications": (list(tpipe.get("notifications") or [])
                          + list(config.get("notifications") or [])),
        "templateVariables": jmap(tvars),
    }
    if tpipe.get("expectedArtifacts"):  # the template's own; an instance's are not merged in
        pipeline["expectedArtifacts"] = expressions.plan(tpipe["expectedArtifacts"], tvars).value
    return Plan(pipeline, tvars, {})


def plan_for_endpoint(template: Mapping[str, Any], config: Mapping[str, Any],
                      expressions: Expressions) -> dict[str, Any]:
    """``POST /v2/pipelineTemplates/plan``: the plan plus the runtime-expression pass Orca runs
    with no trigger and no execution (``expressionEvaluationSummary`` at INFO/ERROR)."""
    result = plan(template, config, expressions, strict=True)
    pipeline = result.pipeline
    parts = {k: pipeline[k] for k in ("stages", "expectedArtifacts") if k in pipeline}
    evaluated = expressions.evaluate(parts, {"parameters": {}, "trigger": None,
                                             "execution": None, "templateVariables": None})
    pipeline.update({k: [jmap(e) for e in v] for k, v in evaluated.value.items()})
    if evaluated.summary:
        pipeline["expressionEvaluationSummary"] = evaluated.summary
    return jmap(pipeline, deep=False)


def execution_stage_order(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stage order of an execution (templated or not): sorted by refId as strings. Every
    recorded execution shows it (stages/check-preconditions/expression-result-types:
    ``1, 10, 11, ..., 19, 2, 20, ..., 9, 99`` for a config listing ``1..22, 99``;
    template-gated-pass: ``deployA, deployB, gate, verify`` for a template listing
    ``gate`` first), while the stage ids were created in config order."""
    return sorted(stages, key=lambda s: str(s.get("refId")))


def validate_template(body: Mapping[str, Any]) -> str | None:
    """Why ``SaveV2PipelineTemplateTask`` would refuse the template, or None."""
    if not body.get("id"):
        return "missing id"
    name = str((body.get("metadata") or {}).get("name") or "")
    if name and not TEMPLATE_NAME.match(name):
        return ("Illegal template name: " + name)
    return None
