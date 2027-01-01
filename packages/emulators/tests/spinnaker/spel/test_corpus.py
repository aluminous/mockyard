"""Replays the recorded expression corpus (Spinnaker 1.25.4 / Orca 2.19.0) through the evaluator.

For each stage the corpus came from, the test rebuilds the execution as it was when the stage
ran (upstream stages as recorded, the stage itself RUNNING with its configured context,
downstream stages NOT_STARTED) and repeats what Orca did: two evaluations of the stage context
before the task ran (``StartStageHandler``, ``RunTaskHandler``), the task copying the variables
into the stage outputs, and one more evaluation afterwards (``CompleteTaskHandler``) in which
the stage's own outputs are visible. Values, JSON types, stage outputs and summary entries
are compared with the recording; see ``corpus_exceptions.py`` for the two reduced checks.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker.spel import (
    EvalContext,
    EvalResult,
    build_functions,
    build_variables,
    evaluate_tree,
    missing_template_variables,
    plan_template_variables,
    to_json_value,
)
from mockyard_emulators.spinnaker.spel.beans import ExecutionView

from .corpus_exceptions import EXCEPTIONS

FIX = Path(__file__).resolve().parents[5] / "fixtures" / "spinnaker" / "1.25.4" / "expressions"
STRUCTURAL = {"refId", "requisiteStageRefIds", "type", "name"}


def _load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def json_type(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int | float):
        return "number"
    return {dict: "object", list: "array", str: "string", type(None): "null"}[type(v)]


def same(a: Any, b: Any) -> bool:
    """Equality that also distinguishes int/float/bool like JSON does."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, float) and isinstance(b, float) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


def _ancestor_refs(stages: list[dict[str, Any]], ref: str) -> set[str]:
    by_ref = {s["refId"]: s for s in stages}
    out: set[str] = set()
    todo = list(by_ref[ref].get("requisiteStageRefIds") or [])
    while todo:
        r = todo.pop()
        if r not in out:
            out.add(r)
            todo.extend(by_ref[r].get("requisiteStageRefIds") or [])
    return out


def eval_time_execution(
    final: dict[str, Any], config: list[dict[str, Any]], target: str, trigger_request: str
) -> dict:
    """The execution as Orca held it while ``target`` started.

    The trigger's maps keep the order of the trigger request (Orca's in-memory
    ``LinkedHashMap``s); the stored execution JSON re-orders them.
    """
    ex = copy.deepcopy(final)
    ex["status"] = "RUNNING"
    request = _load(trigger_request)["request"]["body"]
    ex["trigger"] = {
        **{k: copy.deepcopy(v) for k, v in request.items()},
        **{k: v for k, v in ex["trigger"].items() if k not in request},
    }
    cfg = {s["refId"]: s for s in config}
    tgt_ref = next(s["refId"] for s in ex["stages"] if s["name"] == target)
    upstream = _ancestor_refs(ex["stages"], tgt_ref)
    for s in ex["stages"]:
        if s["refId"] in upstream:
            continue
        s["context"] = {
            k: copy.deepcopy(v) for k, v in cfg[s["refId"]].items() if k not in STRUCTURAL
        }
        s["outputs"] = {}
        s["status"] = "RUNNING" if s["refId"] == tgt_ref else "NOT_STARTED"
        if s["refId"] != tgt_ref:
            s["tasks"] = []
        s.pop("endTime", None)
    return ex


class Fetcher:
    """Serves recorded ``#fromUrl`` responses in call order (deterministic replay)."""

    def __init__(self, bodies: list[str]) -> None:
        self.bodies = list(bodies)

    def __call__(self, url: str) -> str:
        return self.bodies.pop(0)


def run_stage(ex: dict[str, Any], name: str, fetcher: Fetcher | None = None):
    view = ExecutionView(ex)
    stage = next(s for s in ex["stages"] if s["name"] == name)
    clock = iter(range(10**6)).__next__

    def one_pass() -> EvalResult:
        variables = build_variables(view, stage)
        functions = build_functions(ex, stage, fetcher=fetcher)
        return evaluate_tree(
            stage["context"], EvalContext(variables, functions=functions, clock=clock)
        )

    # StartStageHandler, then RunTaskHandler: both evaluate and store the context.
    first = one_pass()
    stage["context"] = first.value
    stage["context"] = one_pass().value
    # EvaluateVariablesTask copies the variables into the outputs.
    stage["outputs"] = {v["key"]: v["value"] for v in stage["context"].get("variables", [])}
    outputs = to_json_value(stage["outputs"])
    # CompleteTaskHandler evaluates again; now the stage's own outputs are visible.
    second = one_pass()
    stage["context"] = second.value
    return first, second, outputs


def _strip_ts(summary: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {
        k: sorted(
            ({kk: vv for kk, vv in e.items() if kk != "timestamp"} for e in v), key=json.dumps
        )
        for k, v in summary.items()
    }


def _corpus() -> dict[str, Any]:
    return _load("corpus.json")


def _template_stage() -> dict[str, Any]:
    tpl = _load("template-expr.json")
    inst = _load("pipeline-expr-template.json")
    tv = {v["name"]: v.get("defaultValue") for v in tpl["variables"]}
    tv.update(inst["variables"])
    planned = plan_template_variables(tpl["pipeline"]["stages"], tv)
    return {"stages": planned.value, "plan": planned}


@pytest.fixture(scope="module")
def replay() -> dict[str, Any]:
    corpus = _corpus()
    by_id = {e["id"]: e for e in corpus["entries"]}
    results: dict[str, tuple[Any, ...]] = {}

    def record(label: str, ex: dict, stage_name: str, final_stage: dict, fetcher=None) -> None:
        first, second, outputs = run_stage(ex, stage_name, fetcher)
        variables = second.value["variables"]
        for i, var in enumerate(variables):
            eid = f"{label}.{var['key']}"
            errs = [e for e in second.errors if e.path == ("variables", i, "value")]
            results[eid] = (to_json_value(var["value"]), errs, outputs.get(var["key"]))
        results[f"_summary.{label}"] = (second.summary(), final_stage)
        results[f"_context.{label}"] = (to_json_value(second.value), final_stage)

    TRIG = "02-trigger-corpus.json"  # noqa: N806
    core_cfg = _load("pipeline-corpus.json")["stages"]
    final = _load("corpus-final.json")
    finals = {s["name"]: s for s in final["stages"]}
    fetch = Fetcher(
        [by_id["core.fromUrl"]["output"], json.dumps(by_id["core.jsonFromUrl"]["output"], indent=2)]
    )
    record(
        "core",
        eval_time_execution(final, core_cfg, "Eval core", TRIG),
        "Eval core",
        finals["Eval core"],
        fetch,
    )
    record(
        "refs",
        eval_time_execution(final, core_cfg, "Eval refs", TRIG),
        "Eval refs",
        finals["Eval refs"],
    )

    strict_final = _load("expr-fail-on-failed-final.json")
    strict_cfg = _load("pipeline-expr-fail-on-failed.json")["stages"]
    record(
        "strict",
        eval_time_execution(
            strict_final, strict_cfg, "Eval strict", "04-trigger-expr-fail-on-failed.json"
        ),
        "Eval strict",
        strict_final["stages"][0],
    )

    tmpl = _template_stage()
    tmpl_final = _load("expr-template-final.json")
    record(
        "template",
        eval_time_execution(
            tmpl_final, tmpl["stages"], "Eval template vars", "09-trigger-expr-template.json"
        ),
        "Eval template vars",
        next(s for s in tmpl_final["stages"] if s["name"] == "Eval template vars"),
    )
    return {"corpus": corpus, "results": results, "plan": tmpl["plan"]}


def _entries() -> list[dict[str, Any]]:
    return _corpus()["entries"]


@pytest.mark.parametrize("entry", _entries(), ids=lambda e: e["id"])
def test_corpus_entry(replay: dict[str, Any], entry: dict[str, Any]) -> None:
    value, errors, output = replay["results"][entry["id"]]
    exc = EXCEPTIONS.get(entry["id"], {})
    assert json_type(value) == entry["outputJsonType"]
    if exc.get("kind") == "partial":
        for f in exc["fields"]:
            got, want = value, entry["output"]
            for part in f.split("."):
                got, want = got[part], want[part]
            assert same(got, want), f
        return
    assert same(value, entry["output"]), (value, entry["output"])
    if "stageOutput" in entry:
        assert same(output, entry["stageOutput"]), (output, entry["stageOutput"])
    expected_errors = exc["errors"] if exc.get("kind") == "correction" else entry["errors"]
    expected_key = exc["summaryKey"] if exc.get("kind") == "correction" else entry["summaryKey"]
    got = [
        {
            "description": e.message,
            "level": e.level,
            **({"exceptionType": e.exception_type} if e.exception_type else {}),
        }
        for e in errors
    ]
    want = [{k: v for k, v in e.items() if k != "timestamp"} for e in expected_errors]
    assert got == want
    if expected_key is not None:
        assert {e.key for e in errors} == {expected_key}


@pytest.mark.parametrize("label", ["core", "refs", "strict", "template"])
def test_stage_summary_matches_recording(replay: dict[str, Any], label: str) -> None:
    mine, final_stage = replay["results"][f"_summary.{label}"]
    recorded = final_stage["context"].get("expressionEvaluationSummary", {})
    assert _strip_ts(mine) == _strip_ts(recorded)


@pytest.mark.parametrize("label", ["core", "refs", "template"])
def test_stage_summary_key_order_is_hashmap_order(replay: dict[str, Any], label: str) -> None:
    mine, final_stage = replay["results"][f"_summary.{label}"]
    assert list(mine) == list(final_stage["context"].get("expressionEvaluationSummary", {}))


def _key_orders(v: Any, path: str = "") -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    if isinstance(v, dict):
        out.append((path, list(v)))
        for k, x in v.items():
            out.extend(_key_orders(x, f"{path}.{k}"))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            out.extend(_key_orders(x, f"{path}[{i}]"))
    return out


@pytest.mark.parametrize("label", ["core", "refs", "strict", "template"])
def test_stored_maps_are_in_hashmap_order(replay: dict[str, Any], label: str) -> None:
    """Orca's transformMap rebuilds every nested map as a java.util.HashMap: key order of each
    variable entry and of map values must match the stored execution."""
    mine, final_stage = replay["results"][f"_context.{label}"]
    variables = final_stage["context"]["variables"]
    want = dict(_key_orders(variables, "variables"))
    got = dict(_key_orders(mine["variables"], "variables"))
    compared = 0
    for path, keys in want.items():
        idx = int(path.split("[")[1].split("]")[0])
        if variables[idx]["key"] == "current_stage" and ".value" in path:
            continue  # snapshot taken by Orca at another moment (corpus_exceptions)
        assert got.get(path) == keys, path
        compared += 1
    assert compared >= len(variables)


def test_every_entry_accounted_for(replay: dict[str, Any]) -> None:
    entries = _entries()
    assert len(entries) == 177
    exact = [e["id"] for e in entries if e["id"] not in EXCEPTIONS]
    assert set(EXCEPTIONS) <= {e["id"] for e in entries}
    assert len(exact) + len(EXCEPTIONS) == 177
    print(f"corpus: {len(exact)} exact, {len(EXCEPTIONS)} with documented reduced checks")


def test_plan_reports_missing_template_variable(replay: dict[str, Any]) -> None:
    # 07-plan-expr-template: 400 "Missing template variable values ...", errors ["nope"]
    plan = _load("07-plan-expr-template.json")
    body = json.loads(plan["response"]["body"]["body"])
    assert missing_template_variables(replay["plan"]) == body["errors"] == ["nope"]


# ------------------------------------------------------------------ Gate evaluateExpression


def _gate_entries() -> list[dict[str, Any]]:
    return [e for e in _entries() if "gateEvaluateExpression" in e]


@pytest.fixture(scope="module")
def gate_final() -> dict[str, Any]:
    return _load("corpus-final.json")


@pytest.mark.parametrize("entry", _gate_entries(), ids=lambda e: e["id"])
def test_gate_evaluate_expression(gate_final: dict[str, Any], entry: dict[str, Any]) -> None:
    """``GET /pipelines/{id}/evaluateExpression`` against the finished execution: the root is
    ``buildExecutionContext(execution)`` (no stage, so no outputs fallback) and the expression
    sits under the key ``expression``."""
    recorded = entry["gateEvaluateExpression"]["body"]
    ex = copy.deepcopy(gate_final)
    bodies = {
        "core.fromUrl": [recorded["result"]],
        "core.jsonFromUrl": [json.dumps(recorded["result"])],
    }.get(entry["id"], [])
    variables = build_variables(ex, None)
    ctx = EvalContext(
        variables, functions=build_functions(ex, None, fetcher=Fetcher(bodies)), clock=lambda: 0
    )
    result = evaluate_tree({"expression": entry["expression"]}, ctx)
    assert same(to_json_value(result.value["expression"]), recorded["result"])
    detail = recorded.get("detail")
    assert _strip_ts(result.summary()) == _strip_ts(detail or {})
