"""Java-faithful text rendering: toString, conversion-service strings, hashing, HashMap order."""

from __future__ import annotations

import pytest

from mockyard_emulators.spinnaker.spel.errors import JavaThrowable
from mockyard_emulators.spinnaker.spel.javatypes import (
    JArray,
    JFloat,
    JLong,
    UnmodifiableMap,
    execution_status,
    type_descriptor,
)
from mockyard_emulators.spinnaker.spel.render import (
    convert_to_boolean,
    convert_to_number,
    convert_to_string,
    double_to_string,
    float_to_string,
    hashmap_order,
    hashset_to_string,
    java_string_hash,
    java_to_string,
    java_trim,
)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (2.5, "2.5"),
        (3.0, "3.0"),
        (-0.0, "-0.0"),
        (0.0, "0.0"),
        (1e10, "1.0E10"),
        (1e7, "1.0E7"),
        (9999999.0, "9999999.0"),
        (0.001, "0.001"),
        (0.0001, "1.0E-4"),
        (123456789.123, "1.23456789123E8"),
        (0.1 + 0.2, "0.30000000000000004"),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (-1.5e-7, "-1.5E-7"),
        (100.0, "100.0"),
    ],
)
def test_double_to_string(value: float, text: str) -> None:
    assert double_to_string(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (2.5, "2.5"),
        (0.1, "0.1"),
        (5.0, "5.0"),
        (1e10, "1.0E10"),
        (16777217.0, "1.6777216E7"),
        (3.14159265, "3.1415927"),
    ],
)
def test_float_to_string(value: float, text: str) -> None:
    assert float_to_string(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "null"),
        (True, "true"),
        (False, "false"),
        (42, "42"),
        (JLong(5), "5"),
        (JFloat(2.5), "2.5"),
        (2.5, "2.5"),
        ("s", "s"),
        ({"a": 1, "b": "two"}, "{a=1, b=two}"),
        ([1, [2, 3], None], "[1, [2, 3], null]"),
        ({"m": {"x": [True]}}, "{m={x=[true]}}"),
        (execution_status("RUNNING"), "RUNNING"),
    ],
)
def test_java_to_string(value: object, text: str) -> None:
    assert java_to_string(value) == text


def test_self_referencing_map() -> None:
    m: dict = {"a": 1}
    m["self"] = m
    assert java_to_string(m) == "{a=1, self=(this Map)}"


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, None),
        ("x", "x"),
        (True, "true"),
        (42, "42"),
        (2.5, "2.5"),
        (1e10, "1.0E10"),
        ([1, 2], "1,2"),
        ([], ""),
        ([1, None, "a"], "1,null,a"),
        ([[1, 2], 3], "1,2,3"),
        (JArray(["a", "b"], "java.lang.String"), "a,b"),
        (execution_status("SUCCEEDED"), "SUCCEEDED"),
    ],
)
def test_conversion_service_strings(value: object, text: str | None) -> None:
    assert convert_to_string(value) == text


def test_map_has_no_string_converter() -> None:
    with pytest.raises(JavaThrowable) as exc:
        convert_to_string({"a": 1})
    assert exc.value.message == (
        "No converter found capable of converting from type [java.util.LinkedHashMap<?, ?>] to "
        "type [java.lang.String]"
    )
    with pytest.raises(JavaThrowable) as exc:
        convert_to_string(UnmodifiableMap({"a": 1}))
    assert "java.util.Collections$UnmodifiableMap<?, ?>" in (exc.value.message or "")
    with pytest.raises(JavaThrowable) as exc:
        convert_to_string([{"a": 1}])
    assert exc.value.java_type == "org.springframework.core.convert.ConversionFailedException"
    assert (
        exc.value.root().java_type == "org.springframework.core.convert.ConverterNotFoundException"
    )


@pytest.mark.parametrize(
    ("value", "result"),
    [
        ("true", True),
        ("YES", True),
        ("on", True),
        ("1", True),
        ("false", False),
        ("no", False),
        ("0", False),
        ("off", False),
        ("", None),
        ("  true ", True),
        (True, True),
        (None, None),
    ],
)
def test_convert_to_boolean(value: object, result: bool | None) -> None:
    assert convert_to_boolean(value) is result


def test_convert_to_boolean_rejects() -> None:
    with pytest.raises(JavaThrowable) as exc:
        convert_to_boolean("nope")
    assert exc.value.root().message == "Invalid boolean value 'nope'"
    with pytest.raises(JavaThrowable) as exc:
        convert_to_boolean(1)
    assert "java.lang.Integer" in (exc.value.message or "")


def test_convert_to_number() -> None:
    assert convert_to_number("12", "java.lang.Integer") == 12
    assert convert_to_number(" 0x10 ", "java.lang.Integer") == 16
    assert convert_to_number(2.9, "java.lang.Integer") == 2
    assert type(convert_to_number("5", "java.lang.Long")) is JLong
    assert convert_to_number("", "java.lang.Integer") is None
    with pytest.raises(JavaThrowable) as exc:
        convert_to_number("abc", "java.lang.Integer")
    assert exc.value.root().message == 'For input string: "abc"'
    with pytest.raises(JavaThrowable):
        convert_to_number(2**40, "java.lang.Integer")


def test_string_hash_matches_java() -> None:
    assert java_string_hash("") == 0
    assert java_string_hash("a") == 97
    assert java_string_hash("hello") == 99162322
    assert java_string_hash("polygenelubricants") == -(2**31)  # Integer.MIN_VALUE
    assert java_string_hash("\U0001f600") == 55357 * 31 + 56832  # UTF-16 surrogate pair


def test_hashmap_order() -> None:
    # recorded: trigger payload {k, n, list, flag} stored as {flag, k, list, n}
    assert hashmap_order(["k", "n", "list", "flag"]) == ["flag", "k", "list", "n"]
    # recorded: variable entries {key, value, description} stored as {description, value, key}
    assert hashmap_order(["key", "value", "description"]) == ["description", "value", "key"]
    # 13 keys: table resized to 32
    keys = [f"k{i}" for i in range(13)]
    assert sorted(hashmap_order(keys)) == sorted(keys)


def test_hashset_to_string() -> None:
    assert hashset_to_string(["value"]) == "[value]"
    assert hashset_to_string(["b", "a"]) == "[a, b]"


def test_java_trim_only_strips_control_and_space() -> None:
    assert java_trim("\t a \n") == "a"
    assert java_trim(" a ") == " a "


def test_type_descriptor() -> None:
    assert type_descriptor({}) == "java.util.LinkedHashMap<?, ?>"
    assert type_descriptor([1]) == "java.util.ArrayList<?>"
    assert type_descriptor("s") == "java.lang.String"
    assert type_descriptor(JArray([], "java.lang.String")) == "java.lang.String[]"
