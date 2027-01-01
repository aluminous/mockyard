"""Tokenizer and parser: grammar, precedence, associativity, error texts and positions."""

from __future__ import annotations

import pytest

from mockyard_emulators.spinnaker.spel import ast
from mockyard_emulators.spinnaker.spel.errors import JavaThrowable, SpelParseError
from mockyard_emulators.spinnaker.spel.parser import Tokenizer, parse
from mockyard_emulators.spinnaker.spel.transform import parse_template, split_template


def shape(n: ast.Node) -> object:
    """Compact structural form of an AST for assertions."""
    if isinstance(n, ast.BinOp):
        return (n.op, shape(n.left), shape(n.right))
    if isinstance(n, ast.Unary):
        return (n.op, shape(n.operand))
    if isinstance(n, ast.Lit):
        return n.value
    if isinstance(n, ast.PropRef):
        return ("?." if n.null_safe else "") + n.name
    if isinstance(n, ast.Ternary):
        return ("?:", shape(n.cond), shape(n.if_true), shape(n.if_false))
    if isinstance(n, ast.Elvis):
        return ("elvis", shape(n.value), shape(n.fallback))
    if isinstance(n, ast.Assign):
        return ("=", shape(n.target), shape(n.value))
    if isinstance(n, ast.Compound):
        return tuple(shape(x) for x in n.nodes)
    if isinstance(n, ast.MethodRef):
        return (n.name + "()", *[shape(a) for a in n.args])
    if isinstance(n, ast.FuncRef):
        return ("#" + n.name, *[shape(a) for a in n.args])
    if isinstance(n, ast.Indexer):
        return ("[]", shape(n.index))
    if isinstance(n, ast.NullLit):
        return None
    return type(n).__name__


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("1 + 2 * 3", ("+", 1, ("*", 2, 3))),
        ("(1 + 2) * 3", ("*", ("+", 1, 2), 3)),
        ("10 - 4 - 3", ("-", ("-", 10, 4), 3)),  # left associative
        ("8 / 4 / 2", ("/", ("/", 8, 4), 2)),
        ("2 ^ 3", ("^", 2, 3)),
        ("-2 ^ 2", ("^", ("-", 2), 2)),  # unary binds tighter than ^
        ("a or b and c", ("or", "a", ("and", "b", "c"))),
        ("a || b && c", ("or", "a", ("and", "b", "c"))),
        ("!a and b", ("and", ("!", "a"), "b")),
        ("not a", ("!", "a")),
        ("1 + 2 == 3", ("==", ("+", 1, 2), 3)),
        ("a eq b", ("==", "a", "b")),
        ("a NE b", ("!=", "a", "b")),
        ("a lt b", ("<", "a", "b")),
        ("a ge b", (">=", "a", "b")),
        ("7 div 2", ("/", 7, 2)),
        ("7 MOD 2", ("%", 7, 2)),
        ("a ? b : c", ("?:", "a", "b", "c")),
        ("a ? b : c ? d : e", ("?:", "a", "b", ("?:", "c", "d", "e"))),  # right assoc
        ("a ?: b ?: c", ("elvis", "a", ("elvis", "b", "c"))),
        ("a = b", ("=", "a", "b")),
        ("a.b.c", ("a", "b", "c")),
        ("a?.b", ("a", "?.b")),
        ("a[0].b", ("a", ("[]", 0), "b")),
        ("s.substring(0, 6)", ("s", ("substring()", 0, 6))),
        ("#toInt(x) + 1", ("+", ("#toInt", "x"), 1)),
        ("x matches '[0-9]+'", ("matches", "x", "[0-9]+")),
        ("x instanceof T(String)", ("instanceof", "x", "TypeRef")),
        ("5 between {1, 10}", ("between", 5, "InlineList")),
        ("'it''s'", "it's"),
        ('"say ""hi"""', 'say "hi"'),
        ("null", None),
        ("NULL", None),
        ("TRUE", True),
        ("0x1F", 31),
        ("2.5", 2.5),
        ("1e3", 1000.0),
    ],
)
def test_precedence_and_forms(src: str, expected: object) -> None:
    assert shape(parse(src)) == expected


def test_numeric_literal_types() -> None:
    from mockyard_emulators.spinnaker.spel.javatypes import JFloat, JLong

    assert type(parse("5L").value) is JLong  # type: ignore[attr-defined]
    assert type(parse("2.5f").value) is JFloat  # type: ignore[attr-defined]
    assert type(parse("2.5d").value) is float  # type: ignore[attr-defined]
    assert shape(parse("3.toString()")) == (3, ("toString()",))  # '3.' then a method


def test_inline_collections() -> None:
    lst = parse("{1, 2, {3}}")
    assert isinstance(lst, ast.InlineList) and lst.constant
    assert not parse("{1, -2}").constant  # type: ignore[attr-defined]  (unary minus)
    m = parse("{'a': 1, b: {2}}")
    assert isinstance(m, ast.InlineMap) and m.constant
    assert isinstance(parse("{:}"), ast.InlineMap)
    assert isinstance(parse("{}"), ast.InlineList)


def test_selection_projection_tokens() -> None:
    n = parse("xs.?[a > 1].![b]")
    assert isinstance(n, ast.Compound)
    assert [type(x).__name__ for x in n.nodes] == ["PropRef", "Selection", "Projection"]
    assert parse("xs.^[a]").nodes[1].variant == "FIRST"  # type: ignore[attr-defined]
    assert parse("xs.$[a]").nodes[1].variant == "LAST"  # type: ignore[attr-defined]


def test_trailing_comma_in_arguments_is_accepted() -> None:
    # Orca rewrites #currentStage() to #currentStage( #root.execution, ) and SpEL accepts it.
    n = parse("#currentStage( #root.execution, )")
    assert isinstance(n, ast.FuncRef) and len(n.args) == 1


@pytest.mark.parametrize(
    ("src", "message"),
    [
        (
            "parameters.x ==",
            "Expression [parameters.x ==] @13: EL1042E: Problem parsing right operand",
        ),
        ("1 +", "Expression [1 +] @2: EL1042E: Problem parsing right operand"),
        ("* 2", "Expression [* 2] @0: EL1070E: Problem parsing left operand"),
        (
            "a b",
            "Expression [a b] @2: EL1041E: After parsing a valid expression, there is still "
            "more data in the expression: 'b'",
        ),
        ("'abc", "Expression ['abc] @0: EL1046E: Cannot find terminating ' for string"),
        ('"abc', 'Expression ["abc] @0: EL1045E: Cannot find terminating " for string'),
        ("a |", "Expression [a |] @2: EL1069E: Missing expected character '|'"),
        ("a.", "Expression [a.] @1: EL1044E: Unexpectedly ran out of input"),
        ("a.1", "Expression [a.1] @1: EL1049E: Unexpected data after '.': '1'"),
        ("f(1", "Expression [f(1] @1: EL1051E: Unexpectedly ran out of arguments"),
        (
            "f(1 2",
            "Expression [f(1 2] @4: EL1043E: Unexpected token. Expected 'rparen())' but was "
            "'literal_int'",
        ),
        ("a ? b", "Expression [a ? b] @5: EL1044E: Unexpectedly ran out of input"),
        (
            "3.4L",
            "Expression [3.4L] @0: EL1048E: Real number cannot be suffixed with a long (L or l) "
            "suffix",
        ),
        ("a\\b", "Expression [a\\b] @1: EL1065E: Unexpected escape character"),
    ],
)
def test_parse_errors(src: str, message: str) -> None:
    with pytest.raises(JavaThrowable) as exc:
        parse(src)
    assert exc.value.message == message


def test_int_literal_overflow_has_no_expression_prefix() -> None:
    with pytest.raises(JavaThrowable) as exc:
        parse("2147483648")
    e = exc.value
    assert e.message == "EL1035E: The value '2147483648' cannot be parsed as an int"
    assert e.root().java_type == "java.lang.NumberFormatException"
    assert parse("2147483647").value == 2147483647  # type: ignore[attr-defined]


def test_unknown_character_is_illegal_state() -> None:
    with pytest.raises(JavaThrowable) as exc:
        parse("a ~ b")
    assert exc.value.java_type == "java.lang.IllegalStateException"
    assert exc.value.message == "Cannot handle (126) '~'"


def test_alternative_operator_words_are_identifiers_after_dot() -> None:
    assert shape(parse("a.eq")) == ("a", "eq")
    tokens = Tokenizer("x div y").process()
    assert [t.kind for t in tokens] == ["IDENTIFIER", "DIV", "IDENTIFIER"]


# --------------------------------------------------------------------------- templates


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("plain", [("plain", False)]),
        ("${a}", [("a", True)]),
        ("${   a   }", [("a", True)]),
        ("x-${a}-y", [("x-", False), ("a", True), ("-y", False)]),
        ("${a}${b}", [("a", True), ("b", True)]),
        ("${ {'k':'v'}['k'] }", [("{'k':'v'}['k']", True)]),
        ("${ '}' + a }", [("'}' + a", True)]),
        ("${ '${x}' }", [("'${x}'", True)]),
        ('${"a}b"}', [('"a}b"', True)]),
        ("$x ${a} $", [("$x ", False), ("a", True), (" $", False)]),
    ],
)
def test_template_split(text: str, parts: list[tuple[str, bool]]) -> None:
    assert [(t, e) for t, e, _ in split_template(text)] == parts


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            "${a",
            "Expression [${a] @0: No ending suffix '}' for expression starting at character 0: ${a",
        ),
        ("${}", "Expression [${}] @0: No expression defined within delimiter '${}' at character 0"),
        (
            "${  }",
            "Expression [${  }] @0: No expression defined within delimiter '${}' at character 0",
        ),
        (
            "${ a) }",
            "Expression [${ a) }] @4: Found closing ')' at position 4 without an opening '('",
        ),
        (
            "${ (a] }",
            "Expression [${ (a] }] @5: Found closing ']' at position 5 but most recent "
            "opening is '(' at position 3",
        ),
        (
            "${ 'a }",
            "Expression [${ 'a }] @3: Found non terminating string literal starting at position 3",
        ),
        (
            "${ (a }",
            "Expression [${ (a }] @6: Found closing '}' at position 6 but most recent "
            "opening is '(' at position 3",
        ),
        ("${ ( '}'", "Expression [${ ( '}'] @3: Missing closing ')' for '(' at position 3"),
    ],
)
def test_template_errors(text: str, message: str) -> None:
    with pytest.raises(SpelParseError) as exc:
        split_template(text)
    assert exc.value.message == message
    assert exc.value.java_type == "org.springframework.expression.ParseException"


def test_first_error_wins_left_to_right() -> None:
    with pytest.raises(JavaThrowable) as exc:
        parse_template("${a ==} ${b")
    assert "EL1042E" in (exc.value.message or "")
