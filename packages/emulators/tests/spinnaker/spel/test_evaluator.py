"""Evaluation semantics beyond the corpus: operators, coercions, access rules, transform rules."""

from __future__ import annotations

from typing import Any

import pytest

from mockyard_emulators.spinnaker.spel import (
    EvalContext,
    build_variables,
    evaluate_string,
    evaluate_tree,
    to_json_value,
)
from mockyard_emulators.spinnaker.spel.render import hashmap_order

from .conftest import make_ctx


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("${1 + 2 * 3}", 7),
        ("${7 / 2}", 3),
        ("${-7 / 2}", -3),  # truncation toward zero
        ("${-7 % 3}", -1),  # sign of the dividend
        ("${7 % -3}", 1),
        ("${7.5 % 2}", 1.5),
        ("${2147483647 + 1}", -2147483648),
        ("${2147483647L + 1}", 2147483648),
        ("${(-2147483647 - 1) * -1}", -2147483648),  # '2147483648' alone is not an int literal
        ("${2 ^ 10}", 1024),
        ("${2 ^ 31}", 2147483648),  # power result beyond int becomes long
        ("${2 ^ -1}", 0),  # (int) 0.5
        ("${2.0 ^ -1}", 0.5),
        ("${1 / 0.0}", float("inf")),
        ("${'n' + 42}", "n42"),
        ("${1 + '2'}", "12"),
        ("${'a' + null}", "anull"),
        ("${null + 'a'}", "nulla"),
        ("${'a' + {1,2}}", "a1,2"),
        ("${'m' + {'k':'v'}}", "m{k=v}"),  # no converter for Map: String.valueOf
        ("${'x' + true}", "xtrue"),
        ("${'x' + 2.5}", "x2.5"),
        ("${'ab' * 3}", "ababab"),
        ("${'c' - 1}", "b"),
        ("${3 == 3.0}", True),
        ("${3L == 3}", True),
        ("${'42' == 42}", False),
        ("${'a' < 'b'}", True),
        ("${null < 1}", True),
        ("${null == null}", True),
        ("${{1,2} == {1,2}}", True),
        ("${true and 'yes'}", True),  # String -> Boolean conversion
        ("${'off' or false}", False),
        ("${!'true'}", False),
        ("${parameters.flag ? 1 : 2}", 1),  # "true" converts
        ("${'' ?: 'x'}", "x"),
        ("${{} ?: 'x'}", []),  # empty list is not "empty" for Elvis
        ("${5 between {5, 5}}", True),
        ("${'b' between {'a', 'c'}}", True),
        ("${'abc' matches 'a.c'}", True),
        ("${'abcd' matches 'a.c'}", False),  # whole-string match
        ("${42 matches '\\d+'}", True),  # left operand converted to String
        ("${null instanceof T(String)}", False),
        ("${1 instanceof T(Integer)}", True),
        ("${1L instanceof T(Integer)}", False),
        ("${2.5 instanceof T(Double)}", True),
    ],
)
def test_operators(val, text: str, value: Any) -> None:
    got = val(text)
    assert got == value and type(got) is type(value)


@pytest.mark.parametrize(
    ("text", "message", "exc_type"),
    [
        ("${1 / 0}", "/ by zero", "java.lang.ArithmeticException"),
        ("${1 % 0}", "/ by zero", "java.lang.ArithmeticException"),
        (
            "${{1} - 1}",
            "EL1030E: The operator 'SUBTRACT' is not supported between objects of type "
            "'java.util.Collections$UnmodifiableRandomAccessList' and 'java.lang.Integer'",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${true + 1}",
            "EL1030E: The operator 'ADD' is not supported between objects of type "
            "'java.lang.Boolean' and 'java.lang.Integer'",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${'x' and true}",
            "Invalid boolean value 'x' - EL1001E: Type conversion problem, cannot "
            "convert from java.lang.String to java.lang.Boolean",
            "java.lang.IllegalArgumentException",
        ),
        (
            "${null ? 1 : 2}",
            "EL1001E: Type conversion problem, cannot convert from null to boolean",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${{1,2} < 3}",
            "EL1013E: Cannot compare instances of class "
            "java.util.Collections$UnmodifiableRandomAccessList and class java.lang.Integer",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${true > 'a'}",
            "class java.lang.String cannot be cast to class java.lang.Boolean "
            "(java.lang.String and java.lang.Boolean are in module java.base of loader 'bootstrap') - "  # noqa: E501
            "EL1013E: Cannot compare instances of class java.lang.Boolean and class java.lang.String",  # noqa: E501
            "java.lang.ClassCastException",
        ),
        (
            "${5 between {1}}",
            "EL1017E: Right operand for the 'between' operator has to be a two-element list",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${1 instanceof 'x'}",
            "EL1028E: The operator 'instanceof' needs the right operand to be a "
            "class, not a 'java.lang.String'",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
        (
            "${null matches 'x'}",
            "EL1037E: First operand to matches operator must be a string. 'null' is not",
            "org.springframework.expression.spel.SpelEvaluationException",
        ),
    ],
)
def test_operator_failures(err, text: str, message: str, exc_type: str) -> None:
    e = err(text)
    assert e.level == "ERROR"
    assert e.message == f"Failed to evaluate {text.replace('$', '')} {message}".replace("$", "")
    assert e.exception_type == exc_type


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("${parameters['x']}", "42"),
        ("${parameters[x]}", "42"),  # bare identifier as map key
        ("${parameters[ 'na' + 'me' ]}", "Golden App"),
        ("${trigger.payload.n}", 3),
        ("${trigger?.payload?.k}", "v"),
        ("${{'a','b'}[1]}", "b"),
        ("${{'a','b'}['1']}", "b"),  # index converted to Integer
        ("${parameters.name[0]}", "G"),
        ("${parameters.csv.split(',')[2]}", "c"),
        ("${parameters.csv.split(',').length}", 3),
        ("${parameters.empty.empty}", True),  # isEmpty() getter on String
        ("${{}.empty}", True),
        ("${{'k': 1}.k}", 1),
        ("${{'k': 1}.nope}", None),
        ("${#root.parameters.x}", "42"),
        ("${#this.parameters.x}", "42"),
        ("${#nope}", None),
    ],
)
def test_access(ev, text: str, value: Any) -> None:
    r = ev(text)
    if value is None:
        assert r.value == text and r.errors[0].level == "INFO"
    else:
        assert not r.errors and r.value == value


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("${{'a'}[-1]}", "Index -1 out of bounds for length 1"),
        ("${'ab'[5]}", "EL1026E: The string has '2' characters, index '5' is invalid"),
        (
            "${parameters.csv.split(',')[9]}",
            "EL1024E: The array has '3' elements, index '9' is invalid",
        ),
        ("${nothing[0]}", "EL1012E: Cannot index into a null value"),
        (
            "${'abc'.foo}",
            "requested getter foo not found on type class java.lang.String - EL1021E: "
            "A problem occurred whilst attempting to access the property 'foo': 'requested getter foo "  # noqa: E501
            "not found on type class java.lang.String'",
        ),
        (
            "${'abc'.class}",
            "found getter for requested class but rejected due to return type class "
            "java.lang.Class - EL1021E: A problem occurred whilst attempting to access the property "  # noqa: E501
            "'class': 'found getter for requested class but rejected due to return type class "
            "java.lang.Class'",
        ),
        (
            "${T(Math).PI}",
            "requested getter PI not found on type class java.lang.Math - EL1021E: A "
            "problem occurred whilst attempting to access the property 'PI': 'requested getter PI not "  # noqa: E501
            "found on type class java.lang.Math'",
        ),
        (
            "${{'a':1}.?[value > 0]}",
            "found getter for requested value but rejected due to return "
            "type class java.lang.Object - EL1021E: A problem occurred whilst attempting to access the "  # noqa: E501
            "property 'value': 'found getter for requested value but rejected due to return type class "  # noqa: E501
            "java.lang.Object'",
        ),
        (
            "${{1,2}.get(0)}",
            "EL1004E: Method call: Method get(java.lang.Integer) cannot be found on "
            "type java.util.CollectionsUnmodifiableRandomAccessList",
        ),
        (
            "${parameters.get('x')}",
            "EL1004E: Method call: Method get(java.lang.String) cannot be found "
            "on type java.util.LinkedHashMap",
        ),
        (
            "${'s'.getClass()}",
            "EL1004E: Method call: Method getClass() cannot be found on type java.lang.String",
        ),
        ("${parameters.name.substring(5, 50)}", "begin 5, end 50, length 10"),
        ("${#nope(1)}", "EL1006E: Function 'nope' could not be found"),
        (
            "${#toInt(1, 2)}",
            "EL1014E: Incorrect number of arguments for function, 2 supplied but function takes 1",
        ),
        (
            "${#toInt(parameters)}",
            "No converter found capable of converting from type "
            "[java.util.LinkedHashMap<?, ?>] to type [java.lang.String] - EL1001E: Type conversion "
            "problem, cannot convert from java.util.LinkedHashMap<?, ?> to java.lang.String",
        ),
        ("${{1}.?['x']}", "EL1016E: Result of selection criteria is not boolean"),
        ("${3.![#this]}", "EL1019E: Projection is not supported on the type 'java.lang.Integer'"),
        ("${nothing.?[true]}", "EL1015E: Cannot perform selection on input data of type 'null'"),
        (
            "${T(java.lang.System).exit(1)}",
            "EL1021E: A problem occurred whilst attempting to access "
            "the property 'java.lang.System': '{1}'",
        ),
    ],
)
def test_access_failures(err, text: str, message: str) -> None:
    e = err(text)
    assert e.level == "ERROR"
    assert e.message == f"Failed to evaluate {text} {message}".replace("$", "")


def test_methods(val) -> None:
    assert val("${parameters.name.replaceAll('(\\w+) (\\w+)', '$2-$1')}") == "App-Golden"
    assert val("${'a1b2'.replaceFirst('[0-9]', '_')}") == "a_b2"
    assert val("${'a,b,,'.split(',')}") == ["a", "b"]  # trailing empties removed
    assert val("${',a'.split(',')}") == ["", "a"]
    assert val("${'a,b,c'.split(',', 2)}") == ["a", "b,c"]
    assert val("${''.split(',')}") == [""]
    assert val("${'abc'.split('')}") == ["a", "b", "c"]
    assert val("${'Hello'.indexOf('l')}") == 2
    assert val("${'Hello'.charAt(1)}") == "e"
    assert val("${'Hello'.equalsIgnoreCase('hello')}") is True
    assert val("${'b'.compareTo('a')}") == 1
    assert val("${' x '.isBlank()}") is False
    assert val("${{3,1,2}.indexOf(2)}") == 2
    assert val("${{1,2,3}.subList(1, 3)}") == [2, 3]
    assert val("${parameters.values().size()}") == 6
    assert val("${parameters.containsValue('42')}") is True
    assert val("${{'a':1}.entrySet()}") == [{"a": 1}]
    assert val("${42.toString()}") == "42"
    assert val("${2.5.intValue()}") == 2
    assert val("${'x'.hashCode()}") == 120
    assert val("${T(Integer).parseInt('12') + 1}") == 13
    assert val("${T(String).join('-', {'a','b'})}") == "a-b"
    assert val("${T(Math).round(2.5)}") == 3
    assert val("${T(Math).abs(-3)}") == 3
    assert val("${T(Boolean).valueOf('TRUE')}") is True
    assert val("${new String('x') + new Integer('2')}") == "x2"


def test_selection_and_projection(val) -> None:
    root = {"xs": [{"n": 1, "t": "a"}, {"n": 2, "t": "b"}, {"n": 3, "t": "a"}]}
    assert val("${xs.?[t == 'a'].![n]}", **root) == [1, 3]
    assert val("${xs.^[t == 'a'].n}", **root) == 1
    assert val("${xs.$[t == 'a'].n}", **root) == 3
    assert val("${xs.![#index]}", **root) == [0, 1, 2]
    assert val("${{1,2,3}.?[#this > #root.parameters.x.length()]}") == [3]
    assert val("${{'a':1,'b':2}.![#this]}") == [{"a": 1}, {"b": 2}]


def test_composite_strings(ev) -> None:
    r = ev("a ${ parameters.nope } b ${parameters.x}")
    # unresolved part is re-rendered with the trimmed source; INFO entry for the whole string
    assert r.value == "a ${parameters.nope} b 42"
    assert [(e.key, e.level) for e in r.errors] == [("a parameters.nope b parameters.x", "INFO")]
    r = ev("${parameters.x}${parameters.flag}")
    assert r.value == "42true" and not r.errors
    r = ev("n=${trigger.payload.n} f=${2.0 / 3}")
    assert r.value == "n=3 f=0.6666666666666666"
    r = ev("list=${parameters.csv.split(',')}")
    assert r.value == "list=a,b,c"


def test_whole_string_keeps_type_and_enum_is_stringified() -> None:
    ex = {"id": "E1", "application": "app", "status": "RUNNING", "stages": [], "trigger": {}}
    ctx = EvalContext(build_variables(ex, None), clock=lambda: 0)
    assert evaluate_string("${execution.status}", ctx).value == "RUNNING"
    assert evaluate_string("${execution.status == 'RUNNING'}", ctx).value is False  # enum != str
    assert evaluate_string("${execution.status.toString() == 'RUNNING'}", ctx).value is True
    assert evaluate_string("${execution.status.name()}", ctx).value == "RUNNING"
    assert evaluate_string("s=${execution.status}", ctx).value == "s=RUNNING"
    assert evaluate_string("${execution.buildTime}", ctx).value == "${execution.buildTime}"


def test_beans_and_rejected_getters() -> None:
    ex = {
        "type": "PIPELINE",
        "id": "E1",
        "application": "app",
        "name": "p",
        "status": "RUNNING",
        "buildTime": 1794506142446,
        "trigger": {"type": "manual", "user": "me", "parameters": {"a": "1"}, "custom": 5},
        "stages": [
            {
                "id": "S1",
                "refId": "1",
                "type": "wait",
                "name": "w",
                "status": "SUCCEEDED",
                "context": {"waitTime": 1},
                "outputs": {"o": 1},
                "tasks": [{"id": "1", "name": "wait", "status": "SUCCEEDED"}],
                "requisiteStageRefIds": [],
            }
        ],
    }
    ctx = EvalContext(build_variables(ex, ex["stages"][0]), clock=lambda: 0)

    def ev(t: str) -> Any:
        return evaluate_string(t, ctx)

    assert ev("${execution.buildTime + 1}").value == 1794506142447
    assert ev("${execution.getId()}").value == "E1"
    assert ev("${execution.trigger.user}").value == "me"
    assert ev("${execution.stages[0].tasks[0].name}").value == "wait"
    assert ev("${execution.stages[0].hasSucceeded}").value is True
    assert ev("${execution.context.o}").value == 1
    assert ev("${o}").value == 1  # the stage's own outputs (StageContext fallback)
    assert ev("${trigger.custom}").value == 5  # the root trigger is a map
    e = ev("${execution.trigger.custom}").errors[0]
    assert (
        "requested getter custom not found on type class "
        "com.netflix.spinnaker.orca.pipeline.model.DefaultTrigger" in e.message
    )
    e = ev("${execution.source}").errors[0]
    assert (
        "rejected due to return type class com.netflix.spinnaker.orca.api.pipeline.models."
        "PipelineExecutionPipelineSource" in e.message
    )
    e = ev("${execution.foo}").errors[0]
    assert e.exception_type == "java.lang.IllegalArgumentException"
    assert ev("${#stage('w')['context']['waitTime']}").value == 1
    e = ev("${#stage('w')['nope']}").errors[0]
    assert e.message.startswith(
        "Failed to evaluate {#stage( #root.execution, 'w')['nope']} requested getter nope not found"
    )
    whole = ev("${#stage('w')}").value
    assert to_json_value(whole)["id"] == "S1"


def test_parameters_default_and_scm_info() -> None:
    ex = {"id": "E", "stages": [], "trigger": {"type": "manual", "parameters": {}}}
    root = build_variables(ex, {"context": {"parameters": {"own": 1}}})
    assert root["parameters"] == {"own": 1}
    root = build_variables(ex, {"context": {}})
    assert dict(root["parameters"]) == {} and root["scmInfo"] is None
    r = evaluate_string("${parameters.x = 1}", EvalContext(root, clock=lambda: 0))
    assert r.errors[0].exception_type == "java.lang.UnsupportedOperationException"
    assert r.errors[0].message == "Failed to evaluate {parameters.x = 1} null"
    jenkins = {
        "id": "E",
        "stages": [],
        "trigger": {
            "type": "jenkins",
            "buildInfo": {
                "scm": [{"branch": "master", "sha1": "a"}, {"branch": "feature", "sha1": "b"}]
            },
        },
    }
    assert build_variables(jenkins, {"context": {}})["scmInfo"]["sha1"] == "b"


def test_assignment_mutates_root_and_can_be_switched_off() -> None:
    params = {"x": "42"}
    ctx = EvalContext({"parameters": params}, clock=lambda: 0)
    assert evaluate_string("${parameters.x = 'changed'}", ctx).value == "changed"
    assert params["x"] == "changed"
    assert evaluate_string("${parameters['y'] = 1}", ctx).value == 1 and params["y"] == 1
    params2 = {"x": "42"}
    off = EvalContext({"parameters": params2}, allow_assignment=False, clock=lambda: 0)
    assert evaluate_string("${parameters.x = 'changed'}", off).value == "changed"
    assert params2["x"] == "42"
    r = evaluate_string("${{'a':1}.a = 2}", ctx)  # constant inline map is unmodifiable
    assert r.errors[0].exception_type == "java.lang.UnsupportedOperationException"


def test_tree_rules() -> None:
    ctx = make_ctx()
    tree = {
        "${parameters.x}": "key evaluated",
        "a": "${parameters.x}",
        "b": "${undefinedThing}",
        "same": "${undefinedThing}",
        "list": ["${undefinedThing}", {"inner": "${nope.x}"}],
        "n": 3,
        "skip": {"raw": "${parameters.x}"},
    }
    r = evaluate_tree(tree, ctx, skip=lambda path, v: path == ("skip",))
    assert r.value["42"] == "key evaluated"
    assert r.value["a"] == "42" and r.value["b"] == "${undefinedThing}"
    assert r.value["skip"] == {"raw": "${parameters.x}"}
    descs = {e.message for e in r.errors}
    # keys whose value equals the failed string; HashSet order
    assert "Failed to evaluate [b, same] : undefinedThing not found" in descs
    assert (
        "Failed to evaluate [inner] EL1007E: Property or field 'x' cannot be found on null" in descs
    )
    assert [e.path for e in r.errors if e.path[:1] == ("list",)] == [
        ("list", 0),
        ("list", 1, "inner"),
    ]
    summary = r.summary()
    assert list(summary) == hashmap_order(["undefinedThing", "nope.x"])
    assert all("timestamp" in x for v in summary.values() for x in v)
    assert summary["undefinedThing"][0] == {
        "description": "Failed to evaluate [b, same] : undefinedThing not found",
        "timestamp": 7,
        "level": "INFO",
    }


def test_top_level_string_has_no_field_names(ev) -> None:
    e = ev("${undefinedThing}").errors[0]
    assert e.message == "Failed to evaluate ${undefinedThing} : undefinedThing not found"
    e = ev("${nope.x}").errors[0]
    assert (
        e.message
        == "Failed to evaluate {nope.x} EL1007E: Property or field 'x' cannot be found on null"
    )


def test_plain_callables_as_functions() -> None:
    ctx = EvalContext({}, functions={"double": lambda v: v * 2}, clock=lambda: 0)
    assert evaluate_string("${#double(21)}", ctx).value == 42
