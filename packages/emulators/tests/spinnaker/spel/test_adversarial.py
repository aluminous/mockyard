"""Hostile inputs: unterminated, deeply nested, huge. Bounded recursion, no blow-ups."""

from __future__ import annotations

import time

import pytest

from mockyard_emulators.spinnaker.spel import (
    EvalContext,
    check_supported,
    evaluate_string,
    evaluate_tree,
)
from mockyard_emulators.spinnaker.spel.errors import Unsupported
from mockyard_emulators.spinnaker.spel.parser import MAX_DEPTH, parse


def ctx() -> EvalContext:
    return EvalContext({"a": {"b": 1}, "s": "x" * 10}, clock=lambda: 0)


@pytest.mark.parametrize(
    "text",
    ["${", "${{", "${'", "${a", "${ a.b", "${ {", "x${a}${", "${${${", "${}}}}", "$${}", "${\\}"],
)
def test_unterminated_and_garbage_leave_text(text: str) -> None:
    r = evaluate_string(text, ctx())
    assert r.value == text
    assert r.errors and all(e.level == "ERROR" for e in r.errors)


def test_deep_parentheses_are_refused_not_crashing() -> None:
    depth = MAX_DEPTH + 10
    text = "${" + "(" * depth + "1" + ")" * depth + "}"
    r = evaluate_string(text, ctx())
    assert r.value == text and r.unsupported
    with pytest.raises(Unsupported):
        parse("(" * 5000 + "1" + ")" * 5000)
    assert check_supported(text)


def test_deep_unary_and_nesting_within_limit() -> None:
    assert evaluate_string("${" + "!" * 40 + "true}", ctx()).value is True
    inside = "${" + "(" * 50 + "1" + ")" * 50 + "}"
    assert evaluate_string(inside, ctx()).value == 1
    nested_lists = "${" + "{" * 30 + "1" + "}" * 30 + "}"
    assert evaluate_string(nested_lists, ctx()).errors == []


def test_deep_data_tree() -> None:
    tree: dict = {"v": "${a.b}"}
    for _ in range(200):
        tree = {"n": tree}
    r = evaluate_tree(tree, ctx())
    node = r.value
    for _ in range(200):
        node = node["n"]
    assert node["v"] == 1


def test_huge_inputs_are_fast() -> None:
    t0 = time.perf_counter()
    long_concat = "${" + " + ".join(["'ab'"] * 2000) + "}"
    assert len(evaluate_string(long_concat, ctx()).value) == 4000
    many = "-".join(["${a.b}"] * 2000)
    assert evaluate_string(many, ctx()).value == "-".join(["1"] * 2000)
    big_literal = "${'" + "x" * 200_000 + "'.length()}"
    assert evaluate_string(big_literal, ctx()).value == 200_000
    unclosed_quotes = "${" + "'a' + " * 3000
    assert evaluate_string(unclosed_quotes, ctx()).errors
    plain = "no expression " * 50_000
    assert evaluate_string(plain, ctx()).value == plain
    wide = {f"k{i}": f"${{a.b + {i}}}" for i in range(3000)}
    assert evaluate_tree(wide, ctx()).value["k2999"] == 3000
    assert time.perf_counter() - t0 < 5


def test_self_referencing_data_does_not_hang() -> None:
    loop: dict = {"x": 1}
    loop["self"] = loop
    r = evaluate_string("v=${'' + loop}", EvalContext({"loop": loop}, clock=lambda: 0))
    assert r.value == "v={x=1, self=(this Map)}"
