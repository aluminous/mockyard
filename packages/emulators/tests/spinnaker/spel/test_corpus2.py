"""Replays the second expression corpus (``expressions-stages/corpus.json``: 69 evaluateVariables
variables and 55 expression preconditions recorded in session 2) through the evaluator.

* ``evaluateVariables`` entries: the execution is rebuilt as Orca held it when the stage ran
  (upstream stages as recorded, the stage RUNNING with its configured context) and the same
  three passes as the first corpus run (``test_corpus.run_stage``).
* ``precondition`` entries: first the stage-start evaluation of the configured expression
  (after v2 planning for template inputs) must give the recorded ``storedExpression`` (a JSON
  boolean when it was written with ``${}``); then the emulator's own
  ``Expressions.evaluate_precondition`` (what ``ExpressionPreconditionTask`` does) runs
  against the synthetic stage at task time and must give the recorded ``expressionResult``,
  pass/fail and summary.

Entries compared in a reduced way are listed in ``corpus_exceptions.EXCEPTIONS2``.
"""

from __future__ import annotations

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker.expressions import Expressions
from mockyard_emulators.spinnaker.spel import (
    EvalContext,
    build_functions,
    build_variables,
    evaluate_tree,
    plan_template_variables,
    to_json_value,
)

from .corpus_exceptions import EXCEPTIONS2
from .test_corpus import _strip_ts, json_type, run_stage, same

FIX = Path(__file__).resolve().parents[5] / "fixtures" / "spinnaker" / "1.25.4"
CORPUS = FIX / "expressions-stages" / "corpus.json"
STRUCTURAL = {"refId", "requisiteStageRefIds", "type", "name"}


@cache
def _load(path: str) -> Any:
    return json.loads((FIX / path).read_text())


def _entries() -> list[dict[str, Any]]:
    return list(_load("expressions-stages/corpus.json")["entries"])


def _folder(entry: dict[str, Any]) -> str:
    return entry["source"].rsplit("/", 1)[0]


def _inputs(folder: str) -> dict[str, dict[str, Any]]:
    """Stage name -> configured stage (pipeline.json, child-pipeline.json, template.json),
    the way pocs/golden/s_expressions2.py matched them."""
    out: dict[str, dict[str, Any]] = {}
    for name in ("pipeline.json", "child-pipeline.json", "template.json"):
        if not (FIX / folder / name).exists():
            continue
        data = _load(f"{folder}/{name}")
        stages = data.get("stages") or (data.get("pipeline") or {}).get("stages") or []
        for st in stages:
            out.setdefault(st["name"], st)
    return out


def _template_variables(folder: str) -> dict[str, Any] | None:
    if not (FIX / folder / "template.json").exists():
        return None
    tpl = _load(f"{folder}/template.json")
    tv = {v["name"]: v.get("defaultValue") for v in tpl.get("variables") or []}
    tv.update(_load(f"{folder}/pipeline.json").get("variables") or {})
    return tv


def _trigger_request(folder: str) -> dict[str, Any] | None:
    found = sorted((FIX / folder).glob("[0-9][0-9]-trigger.json"))
    if not found:
        return None
    return dict(json.loads(found[0].read_text())["request"]["body"])


def _ancestors(stages: list[dict[str, Any]], target: dict[str, Any]) -> set[str]:
    by_ref = {s["refId"]: s for s in stages}
    out: set[str] = set()
    todo = list(target.get("requisiteStageRefIds") or [])
    while todo:
        r = todo.pop()
        if r not in out and r in by_ref:
            out.add(r)
            todo.extend(by_ref[r].get("requisiteStageRefIds") or [])
    return out


def _eval_time_execution(entry: dict[str, Any], target: str) -> dict[str, Any]:
    """The execution as Orca held it while the evaluateVariables stage ``target`` started."""
    folder = _folder(entry)
    final = copy.deepcopy(_load(entry["source"]))
    final["status"] = "RUNNING"
    request = _trigger_request(folder) if entry["source"].endswith("/run-final.json") \
        else None
    if request is not None:
        final["trigger"] = {**copy.deepcopy(request),
                            **{k: v for k, v in final["trigger"].items() if k not in request}}
    inputs = _inputs(folder)
    stage = next(s for s in final["stages"] if s["name"] == target)
    upstream = _ancestors(final["stages"], stage)
    for s in final["stages"]:
        if s["refId"] in upstream or s.get("parentStageId"):
            continue
        cfg = inputs.get(s["name"])
        if s is stage:
            s["context"] = {k: copy.deepcopy(v) for k, v in cfg.items() if k not in STRUCTURAL}
            s["status"] = "RUNNING"
        else:
            if cfg is not None:
                s["context"] = {k: copy.deepcopy(v) for k, v in cfg.items()
                                if k not in STRUCTURAL}
            s["status"] = "NOT_STARTED"
            s["tasks"] = []
        s["outputs"] = {}
        s.pop("endTime", None)
    return final


# ----------------------------------------------------------------- evaluateVariables


@pytest.fixture(scope="module")
def variables_replay() -> dict[str, Any]:
    results: dict[str, Any] = {}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in _entries():
        if e["kind"] == "evaluateVariables":
            groups.setdefault((e["source"], e["stage"]), []).append(e)
    for (_source, stage_name), entries in groups.items():
        ex = _eval_time_execution(entries[0], stage_name)
        _, second, outputs = run_stage(ex, stage_name)
        prefix = entries[0]["id"].rsplit(".", 1)[0]
        for i, var in enumerate(second.value["variables"]):
            errs = [er for er in second.errors if er.path == ("variables", i, "value")]
            results[f"{prefix}.{var['key']}"] = (to_json_value(var["value"]), errs,
                                                 outputs.get(var["key"]))
    return results


def _variable_entries() -> list[dict[str, Any]]:
    return [e for e in _entries() if e["kind"] == "evaluateVariables"]


@pytest.mark.parametrize("entry", _variable_entries(), ids=lambda e: e["id"])
def test_variable_entry(variables_replay: dict[str, Any], entry: dict[str, Any]) -> None:
    value, errors, _output = variables_replay[entry["id"]]
    exc = EXCEPTIONS2.get(entry["id"], {})
    assert json_type(value) == entry["outputJsonType"]
    if exc.get("kind") == "partial":
        for f in exc["fields"]:
            got, want = value, entry["output"]
            for part in f.split("."):
                got, want = got[part], want[part]
            assert same(got, want), f
        return
    assert same(value, entry["output"]), (value, entry["output"])
    got = [{"description": er.message, "level": er.level,
            **({"exceptionType": er.exception_type} if er.exception_type else {})}
           for er in errors]
    want = [{k: v for k, v in er.items() if k != "timestamp"} for er in entry["errors"]]
    assert got == want
    if entry["summaryKey"] is not None:
        assert {er.key for er in errors} == {entry["summaryKey"]}


# ----------------------------------------------------------------- preconditions


def _precondition_entries() -> list[dict[str, Any]]:
    return [e for e in _entries() if e["kind"] == "precondition"]


def _child(final: dict[str, Any], entry: dict[str, Any]) -> tuple[dict, dict]:
    parent = next(s for s in final["stages"] if s["name"] == entry["parentStage"]
                  and not s.get("parentStageId"))
    index = int(entry["id"].rsplit("#", 1)[1])
    children = [s for s in final["stages"] if s.get("parentStageId") == parent["id"]]
    return parent, children[index]


def _stage_start_value(entry: dict[str, Any], parent: dict[str, Any],
                       ex: dict[str, Any]) -> Any:
    """The configured expression after planning and the creation/stage-start passes."""
    given = entry["expression"]
    tv = _template_variables(_folder(entry))
    if tv is not None and isinstance(given, str) and "templateVariables" in given:
        given = plan_template_variables({"expression": given}, tv).value["expression"]
    ctx = EvalContext(build_variables(ex, parent), functions=build_functions(ex, parent))
    return to_json_value(evaluate_tree({"expression": given}, ctx).value["expression"])


@pytest.mark.parametrize("entry", _precondition_entries(), ids=lambda e: e["id"])
def test_precondition_entry(entry: dict[str, Any]) -> None:
    final = _load(entry["source"])
    ex = copy.deepcopy(final)
    ex["status"] = "RUNNING"
    parent, child = _child(ex, entry)
    if "expression" in (child["context"].get("context") or {}) or entry["expression"]:
        stored = _stage_start_value(entry, parent, ex)
        assert same(stored, entry["storedExpression"]), (stored, entry["storedExpression"])
    # the synthetic stage at task time: RUNNING, context as planned (no result yet)
    child["status"] = "RUNNING"
    child.pop("endTime", None)
    inner = {k: v for k, v in (child["context"].get("context") or {}).items()
             if k != "expressionResult"}
    child["context"] = {k: v for k, v in child["context"].items()
                        if k not in ("expressionEvaluationSummary", "exception")}
    child["context"]["context"] = inner
    expressions = Expressions(fetcher=None)
    result = expressions.evaluate_precondition(
        inner.get("expression", "false"), expressions.stage_variables(ex, child),
        execution=ex, stage=child)
    assert result.value == entry["output"], (result.value, entry["output"])
    assert (result.value.lower() == "true") == entry["passed"]
    want = entry.get("expressionEvaluationSummary") or {}
    assert _strip_ts(result.summary) == _strip_ts(want)
    if want:
        # stored with Orca's "Failed Expression Evaluation" exception
        errors = entry["exception"]["details"]["errors"]
        assert errors == result.errors
    else:
        assert entry.get("exception") is None


def test_every_entry_accounted_for() -> None:
    entries = _entries()
    assert len(entries) == 124
    kinds = {k: sum(1 for e in entries if e["kind"] == k)
             for k in ("evaluateVariables", "precondition")}
    assert kinds == {"evaluateVariables": 69, "precondition": 55}
    assert set(EXCEPTIONS2) <= {e["id"] for e in entries}
    exact = [e for e in entries if e["id"] not in EXCEPTIONS2]
    print(f"corpus 2: {len(exact)} exact, {len(EXCEPTIONS2)} with documented reduced checks")
