"""A deliberately small JSONPath subset for request matchers.

Supported: ``$`` followed by any number of ``.name``, ``['name']`` / ``["name"]`` and ``[<int>]``
steps, e.g. ``$.a.b``, ``$['a-b']``, ``$.items[0].id``. Anything else (wildcards, filters,
slices, recursive descent) is rejected with :class:`JsonPathError` so a matcher never silently
means something other than what it says.
"""

from __future__ import annotations

import json
import re
from typing import Any

_MISSING = object()
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_INDEX = re.compile(r"\[(-?\d+)\]")
_QUOTED = re.compile(r"""\[(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")\]""")


class JsonPathError(ValueError):
    pass


def parse(path: str) -> tuple[str | int, ...]:
    """Split ``path`` into keys (str) and list indexes (int)."""
    if not isinstance(path, str) or not path.startswith("$"):
        raise JsonPathError(f"JSON path {path!r} must start with '$' (for example '$.items[0].id')")
    steps: list[str | int] = []
    i = 1
    while i < len(path):
        if path[i] == "." and (m := _NAME.match(path, i + 1)):
            steps.append(m.group(0))
            i = m.end()
        elif m := _INDEX.match(path, i):
            steps.append(int(m.group(1)))
            i = m.end()
        elif m := _QUOTED.match(path, i):
            raw = m.group(1) if m.group(1) is not None else m.group(2)
            steps.append(re.sub(r"\\(.)", r"\1", raw))
            i = m.end()
        else:
            raise JsonPathError(
                f"unsupported JSON path {path!r} at position {i}: only $.name, $['name'] and "
                "$.list[0] steps are supported (no wildcards, filters, slices or '..')"
            )
    return tuple(steps)


def lookup(document: Any, path: str) -> Any:
    """Value at ``path`` or :data:`MISSING`."""
    value = document
    for step in parse(path):
        if isinstance(step, int):
            if not isinstance(value, list) or not -len(value) <= step < len(value):
                return _MISSING
            value = value[step]
        else:
            if not isinstance(value, dict) or step not in value:
                return _MISSING
            value = value[step]
    return value


MISSING = _MISSING


def as_string(value: Any) -> str:
    """Comparison form: strings as-is, anything else as compact JSON (``3``, ``true``, ``null``)."""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def matches(document: Any, expected: dict[str, Any]) -> bool:
    """True when every path exists and its value equals the expected value, compared as strings."""
    for path, want in expected.items():
        got = lookup(document, path)
        if got is _MISSING or as_string(got) != as_string(want):
            return False
    return True
