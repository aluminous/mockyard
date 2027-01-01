"""Each helper function: results, Orca's error texts, fetcher/lookup injection."""

from __future__ import annotations

from typing import Any

import pytest

from mockyard_emulators.spinnaker.spel import (
    EvalContext,
    build_functions,
    build_variables,
    evaluate_string,
    to_json_value,
)
from mockyard_emulators.spinnaker.spel.functions import jackson_dumps, read_properties

EXECUTION: dict[str, Any] = {
    "type": "PIPELINE",
    "id": "EXEC1",
    "application": "app",
    "name": "pipe",
    "status": "RUNNING",
    "trigger": {
        "type": "manual",
        "user": "me",
        "parameters": {"x": "42"},
        "resolvedExpectedArtifacts": [
            {"boundArtifact": {"type": "docker/image", "name": "img", "reference": "img:1"}},
        ],
    },
    "stages": [
        {
            "id": "S1",
            "refId": "1",
            "type": "manualJudgment",
            "name": "Judge",
            "status": "SUCCEEDED",
            "context": {"judgmentInput": "ship it"},
            "outputs": {"artifacts": [{"name": "a1"}]},
            "requisiteStageRefIds": [],
        },
        {
            "id": "S2",
            "refId": "2",
            "type": "deployManifest",
            "name": "Deploy",
            "status": "SUCCEEDED",
            "context": {
                "manifests": [
                    {
                        "kind": "Deployment",
                        "spec": {"template": {"metadata": {"labels": {"app": "web"}}}},
                    }
                ]
            },
            "outputs": {},
            "requisiteStageRefIds": ["1"],
        },
        {
            "id": "S3",
            "refId": "3",
            "type": "deploy",
            "name": "Classic",
            "status": "SUCCEEDED",
            "context": {
                "region": "r1",
                "account": "acc",
                "deploy.server.groups": {"r1": ["sg-v001"]},
                "kato.tasks": [{"resultObjects": [{"deployments": [{"x": 1}]}]}],
            },
            "outputs": {},
            "requisiteStageRefIds": ["2"],
        },
        {
            "id": "S4",
            "refId": "4",
            "type": "evaluateVariables",
            "name": "Here",
            "status": "RUNNING",
            "context": {},
            "outputs": {},
            "requisiteStageRefIds": ["3"],
        },
    ],
}


def run(text: str, **kw: Any):
    stage = EXECUTION["stages"][3]
    ctx = EvalContext(
        build_variables(EXECUTION, stage),
        functions=build_functions(EXECUTION, stage, **kw),
        clock=lambda: 0,
    )
    return evaluate_string(text, ctx)


def ok(text: str, **kw: Any) -> Any:
    r = run(text, **kw)
    assert not r.errors, r.errors
    return r.value


def fail(text: str, **kw: Any):
    r = run(text, **kw)
    assert r.value == text and len(r.errors) == 1, r.errors
    return r.errors[0]


def test_kork_string_functions() -> None:
    assert ok("${#toInt('42') + 1}") == 43
    assert ok("${#toInt(7)}") == 7  # Integer argument converted to String first
    assert ok("${#toFloat('2.5') * 2}") == 5.0
    assert ok("${#toFloat('0.1')}") == 0.1  # Float, written as Jackson writes floats
    assert ok("${#toBoolean('TRUE')}") is True
    assert ok("${#toBoolean('yes')}") is False  # Boolean.valueOf, not Spring conversion
    assert ok("${#toBase64('hello')}") == "aGVsbG8="
    assert ok("${#fromBase64('aGVsbG8=')}") == "hello"
    assert ok("${#alphanumerical('a-b_c 1!')}") == "abc1"


def test_function_failures() -> None:
    e = fail("${#toInt('abc')}")
    assert e.message == (
        "Failed to evaluate {#toInt('abc')} For input string: \"abc\" - EL1023E: A "
        "problem occurred whilst attempting to invoke the function 'toInt': 'null'"
    )
    assert e.exception_type == "java.lang.NumberFormatException"
    assert fail("${#toInt(null)}").message.startswith(
        "Failed to evaluate {#toInt(null)} null - EL1023E"
    )
    assert fail("${#toFloat('x')}").exception_type == "java.lang.NumberFormatException"
    assert fail("${#fromBase64('%%')}").exception_type == "java.lang.IllegalArgumentException"


def test_to_json_and_read_json() -> None:
    assert ok("${#toJson({'a': 1, 'b': {2.5, true, null}})}") == '{"a":1,"b":[2.5,true,null]}'
    assert ok("${#toJson(1.0E10)}") == "1.0E10"
    assert ok("${#toJson('s')}") == '"s"'
    assert ok("${#toJson(execution.status)}") == '"RUNNING"'
    e = fail("${#toJson({'a': '${x}'})}")
    assert e.message == (
        "Failed to evaluate {#toJson({'a': '{x}'})} result for toJson cannot "
        "contain an expression - EL1023E: A problem occurred whilst attempting to "
        "invoke the function 'toJson': 'null'"
    )
    assert ok("${#readJson('{\"a\": [1, 2.5, 3000000000]}').a[2]}") == 3000000000
    assert ok("${#readJson('[1,2]').size()}") == 2
    e = fail("${#readJson('nope')}")
    assert e.exception_type == "com.fasterxml.jackson.core.JsonParseException"
    assert e.message.startswith("Failed to evaluate {#readJson('nope')} ")
    assert ok("${#readYaml('a: [1, yes]').a[1]}") is True
    assert ok("${#readAllYaml('a: 1\n---\nb: 2').size()}") == 2


def test_jackson_dumps_numbers_and_beans() -> None:
    assert (
        jackson_dumps({"f": 2.0, "big": 10**12, "s": "é/\n"})
        == '{"f":2.0,"big":1000000000000,"s":"é/\\n"}'
    )


def test_stage_functions() -> None:
    assert ok("${#stage('Judge').status}") == "SUCCEEDED"
    assert ok("${#stage('S2').name}") == "Deploy"  # by id too
    assert ok("${#stageByRefId('2').type}") == "deployManifest"
    assert ok("${#stageExists('Judge')}") is True
    assert ok("${#stageExists('Nope')}") is False
    assert ok("${#judgment('Judge')}") == "ship it"
    assert ok("${#judgement('Judge')}") == "ship it"
    assert to_json_value(ok("${#currentStage()}"))["id"] == "S4"
    e = fail("${#stage('Nope').name}")
    assert e.key == "#stage( #root.execution, 'Nope').name"
    assert e.message == (
        "Failed to evaluate {#stage( #root.execution, 'Nope').name} Unable to locate [Nope] using "
        "#stage(Nope) in execution EXEC1 - EL1023E: A problem occurred whilst attempting to invoke "
        "the function 'stage': 'null'"
    )
    assert e.exception_type == "com.netflix.spinnaker.kork.expressions.SpelHelperFunctionException"
    e = fail("${#stageByRefId('9')}")
    assert "Unable to locate [9] using #stageByRefId(9) in execution EXEC1" in e.message
    e = fail("${#judgment('Deploy')}")
    assert (
        "Unable to locate manual Judgment stage [Deploy] using #judgment(Deploy) in execution "
        "EXEC1. Stage doesn't exist or doesn't contain judgmentInput in its context  - EL1023E"
        in e.message
    )


def test_current_stage_needs_execution_context() -> None:
    ctx = EvalContext(build_variables(EXECUTION, None), clock=lambda: 0)
    r = evaluate_string("${#currentStage()}", ctx)
    assert r.errors[0].key == "#currentStage( #root.execution, )"
    assert "An execution context is required for this function" in r.errors[0].message


def test_execution_aware_function_without_execution_is_npe() -> None:
    r = evaluate_string("${#stage('x')}", EvalContext({}, clock=lambda: 0))
    assert r.errors[0].exception_type == "java.lang.NullPointerException"
    assert r.errors[0].message.endswith(
        "EL1023E: A problem occurred whilst attempting to invoke the function 'stage': 'null'"
    )


def test_deploy_and_artifact_functions() -> None:
    groups = ok("${#deployedServerGroups()}")
    assert groups[0]["serverGroup"] == "sg-v001" and groups[0]["deployments"] == [{"x": 1}]
    assert ok("${#deployedServerGroups('Classic')[0].region}") == "r1"
    assert ok("${#deployedServerGroups('Other')}") == []
    assert ok("${#manifestLabelValue('Deploy', 'Deployment', 'app')}") == "web"
    e = fail("${#manifestLabelValue('Deploy', 'Service', 'app')}")
    assert "Only Deployments and ReplicaSets are valid kinds for this function" in e.message
    assert ok("${#triggerResolvedArtifact('img').reference}") == "img:1"
    assert ok("${#triggerResolvedArtifactByType('docker/image').name}") == "img"
    assert (
        "Unable to locate resolved artifact zz in trigger execution EXEC1."
        in fail("${#triggerResolvedArtifact('zz')}").message
    )
    assert ok("${#resolvedArtifacts()}") == [{"name": "a1"}]


def test_url_functions_need_a_fetcher() -> None:
    r = run("${#fromUrl('http://x/y')}")
    assert r.value == "${#fromUrl('http://x/y')}"
    assert r.unsupported and r.errors[0].unsupported
    pages = {"http://x/j": '{"a": 1}', "http://x/p": "a=1\nb : two\n# c\nd\\\n  e=3"}
    assert ok("${#fromUrl('http://x/j')}", fetcher=pages.__getitem__) == '{"a": 1}'
    assert ok("${#jsonFromUrl('http://x/j').a}", fetcher=pages.__getitem__) == 1
    assert ok("${#propertiesFromUrl('http://x/p')}", fetcher=pages.__getitem__) == {
        "a": "1",
        "b": "two",
        "de": "3",
    }
    e = fail("${#fromUrl('http://x/missing')}", fetcher=pages.__getitem__)
    assert e.message.startswith("Failed to evaluate {#fromUrl('http://x/missing')} ")
    assert e.exception_type == "java.io.IOException"


def test_pipeline_id_needs_lookup() -> None:
    assert run("${#pipelineId('p')}").unsupported
    lookup = {("app", "p"): "PID"}.get

    def fn(app: str, name: str) -> Any:
        return lookup((app, name))

    assert ok("${#pipelineId('p')}", pipeline_lookup=fn) == "PID"
    assert (
        "Pipeline with name 'q' could not be found on application app"
        in fail("${#pipelineId('q')}", pipeline_lookup=fn).message
    )
    assert run("${#pipelineIdOrNull('q')}", pipeline_lookup=fn).errors[0].level == "INFO"


def test_deployed_server_groups_alias_rewrite() -> None:
    # Orca rewrites the bare word (legacy variable) into a function call
    assert ok("${deployedServerGroups[0].account}") == "acc"


def test_read_properties() -> None:
    assert read_properties("k=v\n! c\nx:1\nescaped\\=key = val\\tue") == {
        "k": "v",
        "x": "1",
        "escaped=key": "val\tue",
    }


@pytest.mark.parametrize("name", ["toJson", "toInt", "stage", "judgment", "fromUrl"])
def test_build_functions_returns_callables(name: str) -> None:
    assert callable(build_functions(EXECUTION, None)[name])
