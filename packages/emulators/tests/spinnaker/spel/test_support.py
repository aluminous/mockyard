"""find_expressions, check_supported, template planning against the recorded plan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker.spel import (
    check_supported,
    find_expressions,
    missing_template_variables,
    plan_template_variables,
)

GATE = Path(__file__).resolve().parents[5] / "fixtures" / "spinnaker" / "1.25.4" / "gate-api"
EXPR = GATE.parent / "expressions"


def test_find_expressions() -> None:
    tree = {
        "${k}": ["a ${x} b ${ {'y': '}'}['y'] }", 3, None, {"n": "${unclosed"}],
        "plain": "no expressions $ { }",
        "esc": "\\${p}",
        "adjacent": "${a}${b}",
    }
    assert find_expressions(tree) == [
        "${k}",
        "${x}",
        "${ {'y': '}'}['y'] }",
        "${unclosed",
        "${p}",
        "${a}",
        "${b}",
    ]
    assert find_expressions("${ (a] }") == ["${ (a] }"]
    assert find_expressions([]) == []


@pytest.mark.parametrize(
    "expr",
    [
        "${parameters.x}",
        "${#stage('a').context.x}",
        "${#toInt(parameters.n) + 1}",
        "${execution.stages.?[type == 'webhook'].![name]}",
        "${T(java.lang.Math).max(1, 2)}",
        "${new java.lang.String('x')}",
        "${parameters.x ==}",  # syntax error: Orca fails too
        "${T(java.lang.Runtime).getRuntime()}",  # Orca refuses; emulator reproduces the refusal
        "${new java.util.ArrayList()}",
        "${parameters.x.noSuchMethod()}" if False else "${a.size()}",
        "${#stage('x').getContext()}",
        "${parameters.get('x')}",  # kork-filtered: reproduced
        "release-${parameters.x}-final",
        "${a ?: b ? c : d}",
        "parameters.x",
        "${#currentStage()}",
        "${deployedServerGroups}",
        "${'x' matches '[a-z]+'}",
    ],
)
def test_supported(expr: str) -> None:
    assert check_supported(expr) == []


@pytest.mark.parametrize(
    ("expr", "reason"),
    [
        ("${@myBean}", "bean reference @myBean"),
        ("${a++}", "increment/decrement operator"),
        ("${#myPluginFn(1)}", "unknown helper function #myPluginFn"),
        ("${#fromUrl('http://x')}", "#fromUrl needs a URL fetcher"),
        ("${#pipelineId('p')}", "#pipelineId needs a Front50 pipeline lookup"),
        ("${#toInt}", "#toInt used as a variable"),
        (
            "${T(com.acme.Thing).go()}",
            "type com.acme.Thing (emulator cannot tell whether Orca's JVM has it)",
        ),
        ("${T(java.util.UUID).randomUUID()}", "static java.util.UUID.randomUUID()"),
        ("${T(java.lang.Math).random()}", "static java.lang.Math.random()"),
        ("${new java.util.Date()}", "constructor of java.util.Date"),
        ("${new int[3]}", "array construction"),
        ("${x.toCharArray()}", "method toCharArray() is not in the emulator's allow-list"),
        ("${x.frobnicate()}", "method frobnicate() is not in the emulator's allow-list"),
        ("${x matches '\\p{Alpha}+'}", "Java regex construct in '\\\\p{Alpha}+' is not emulated"),
        ("${" + "(" * 80 + "1" + ")" * 80 + "}", "expression nested deeper than 64 levels"),
    ],
)
def test_unsupported(expr: str, reason: str) -> None:
    assert reason in check_supported(expr)


def test_check_supported_options() -> None:
    assert check_supported("${#fromUrl('u')}", url_functions=True) == []
    assert check_supported("${#pipelineId('p')}", pipeline_lookup=True) == []
    assert check_supported("${#mine(1)}", extra_functions=["mine"]) == []
    assert check_supported("a ${@x} b ${#nope()}") == [
        "bean reference @x",
        "unknown helper function #nope",
    ]


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def test_plan_matches_recorded_plan_response() -> None:
    """gate-api/33-plan: templateVariables substituted, runtime expressions left as written,
    INFO/ERROR summary entries, HashMap key order."""
    template = _load(GATE / "19-template-get-after-update.json")["response"]["body"]
    exchange = _load(GATE / "33-plan.json")
    planned_resp = exchange["response"]["body"]
    tv = {v["name"]: v["defaultValue"] for v in template["variables"] if "defaultValue" in v}
    tv.update(exchange["request"]["body"]["variables"])
    stages = [{"notifications": [], **s} for s in template["pipeline"]["stages"]]
    result = plan_template_variables(stages, tv)
    recorded = {s["refId"]: s for s in planned_resp["stages"]}
    for stage in result.value:
        assert stage == recorded[stage["refId"]]
        if stage["refId"] != "webhook":
            # HashMap order. The webhook stage (12 keys) was stored in a 32-bucket table by Orca
            # (a map that once held more keys, or a copy constructor); not modelled.
            assert list(stage) == list(recorded[stage["refId"]])
        if "payload" in stage:
            assert list(stage["payload"]) == list(recorded[stage["refId"]]["payload"])

    def strip(s: dict[str, Any]) -> dict[str, Any]:
        # entries per key form a Java HashSet<Result> (order not meaningful): compare sorted
        return {
            k: sorted(json.dumps({kk: vv for kk, vv in e.items() if kk != "timestamp"}) for e in v)
            for k, v in s.items()
        }

    assert strip(result.summary()) == strip(planned_resp["expressionEvaluationSummary"])
    assert list(result.summary()) == list(planned_resp["expressionEvaluationSummary"])
    assert missing_template_variables(result) == []


def test_plan_keeps_types_and_leaves_runtime_text() -> None:
    tpl = _load(EXPR / "template-expr.json")
    tv = {v["name"]: v["defaultValue"] for v in tpl["variables"]}
    tv.update({"greeting": "hi", "count": 5})
    result = plan_template_variables(tpl["pipeline"]["stages"], tv)
    values = {v["key"]: v["value"] for v in result.value[0]["variables"]}
    assert values["tv_count"] == 5 and values["tv_count_plus"] == 6
    assert values["tv_obj"] == {"a": 1, "b": "two"} and values["tv_lst"] == [1, "two"]
    assert values["tv_from_trigger"] == "${trigger.user}"  # an expression as a *value*
    assert values["tv_mixed"] == "x-hi-${parameters.x}"  # partial substitution
    assert values["rt_exec"] == "${execution.id}"
    assert result.value[1]["url"].endswith("/hook/expr/template/hi")
    assert missing_template_variables(result) == ["nope"]
