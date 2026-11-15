from __future__ import annotations

import pytest

from mockyard.mocks import jsonpath

DOC = {"a": {"b": 1, "c-d": "x"}, "items": [{"id": 7}, {"id": "8"}], "flag": True, "n": None}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("$.a.b", 1),
        ("$['a']['c-d']", "x"),
        ('$["a"].b', 1),
        ("$.items[0].id", 7),
        ("$.items[-1].id", "8"),
        ("$.flag", True),
        ("$.n", None),
    ],
)
def test_lookup(path, expected):
    assert jsonpath.lookup(DOC, path) == expected


def test_missing():
    assert jsonpath.lookup(DOC, "$.a.zz") is jsonpath.MISSING
    assert jsonpath.lookup(DOC, "$.items[5]") is jsonpath.MISSING
    assert jsonpath.lookup("text", "$.a") is jsonpath.MISSING


@pytest.mark.parametrize("bad", ["a.b", "$..a", "$.items[*]", "$.items[0:1]", "$[?(@.a)]", "$.a b"])
def test_rejects_unsupported(bad):
    with pytest.raises(jsonpath.JsonPathError):
        jsonpath.parse(bad)


def test_values_compare_as_strings():
    assert jsonpath.matches(DOC, {"$.a.b": "1", "$.items[1].id": 8, "$.flag": "true"})
    assert jsonpath.matches(DOC, {"$.n": "null"})
    assert not jsonpath.matches(DOC, {"$.a.b": "2"})
    assert not jsonpath.matches(DOC, {"$.missing": "None"})
