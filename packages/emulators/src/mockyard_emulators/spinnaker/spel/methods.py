"""The explicit allow-list of Java methods the emulator implements.

Each entry reproduces the JDK 11 method (``String``, ``List``, ``Map``, boxed numbers) as
Orca's ``FilteredMethodResolver`` exposes it: methods whose return type kork rejects
(``Object``: ``List.get``, ``Map.get``, ``Map.getOrDefault``, ``Map.Entry.getKey``; ``Class``:
``getClass``) are deliberately absent, because real Orca reports them as not found.

``call_method`` returns ``(found, result)``; a method the JDK has but the emulator does not
implement raises :class:`Unsupported` instead of pretending it does not exist.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

from mockyard_emulators.spinnaker.spel.errors import (
    IAE,
    INDEX_OOB,
    NPE,
    STRING_INDEX_OOB,
    JavaThrowable,
    Unsupported,
    spel_error,
)
from mockyard_emulators.spinnaker.spel.javatypes import (
    INT_MAX,
    INT_MIN,
    Bean,
    JArray,
    JChar,
    JEntry,
    JEnum,
    JFloat,
    JLong,
    is_number,
    java_class_name,
    wrap_int,
    wrap_long,
)
from mockyard_emulators.spinnaker.spel.render import (
    convert_to_number,
    convert_to_string,
    java_hash,
    java_to_string,
    java_trim,
    parse_int,
    parse_java_double,
)

Impl = Callable[..., Any]


def _s(v: Any) -> str:
    """A ``String``/``CharSequence`` parameter (null -> NullPointerException)."""
    if v is None:
        raise JavaThrowable(NPE, None)
    if isinstance(v, str):
        return str(v)
    converted = convert_to_string(v)
    if converted is None:
        raise JavaThrowable(NPE, None)
    return converted


def _i(v: Any) -> int:
    """An ``int`` parameter (SpEL converts numbers and numeric strings)."""
    if isinstance(v, int) and not isinstance(v, bool) and INT_MIN <= v <= INT_MAX:
        return int(v)
    if v is None:
        raise JavaThrowable(NPE, None)
    try:
        n = convert_to_number(v, "java.lang.Integer")
    except JavaThrowable as e:
        raise spel_error("TYPE_CONVERSION_ERROR", java_class_name(v), "int", cause=e) from None
    if n is None:
        raise JavaThrowable(NPE, None)
    return int(n)


# --------------------------------------------------------------------- java.lang.String


def java_split(s: str, regex: str, limit: int = 0) -> JArray:
    """``String.split(regex, limit)``."""
    from mockyard_emulators.spinnaker.spel.evaluator import java_regex

    pattern = java_regex(regex)
    if s == "":
        return JArray([""], "java.lang.String")
    parts: list[str] = []
    index = 0
    for m in pattern.finditer(s):
        if limit > 0 and len(parts) >= limit - 1:
            break
        if m.end() == 0:
            continue  # zero-width match at the beginning never yields a leading ""
        if m.start() == m.end() and m.start() == index and parts and m.start() == len(s):
            continue
        parts.append(s[index : m.start()])
        index = m.end()
    if index == 0 and not parts:
        return JArray([s], "java.lang.String")
    parts.append(s[index:])
    if limit == 0:
        while parts and parts[-1] == "":
            parts.pop()
    return JArray(parts, "java.lang.String")


def java_replacement(repl: str) -> Callable[[re.Match[str]], str]:
    """Translate a ``Matcher.replaceAll`` replacement (``$1``, ``${name}``, ``\\$``)."""
    pieces: list[tuple[str, Any]] = []
    i = 0
    while i < len(repl):
        ch = repl[i]
        if ch == "\\":
            i += 1
            if i >= len(repl):
                raise JavaThrowable(IAE, "character to be escaped is missing")
            pieces.append(("lit", repl[i]))
            i += 1
        elif ch == "$":
            i += 1
            if i >= len(repl):
                raise JavaThrowable(IAE, "Illegal group reference: group index is missing")
            if repl[i] == "{":
                end = repl.find("}", i)
                if end < 0:
                    raise JavaThrowable(IAE, "named capturing group is missing trailing '}'")
                pieces.append(("name", repl[i + 1 : end]))
                i = end + 1
            elif repl[i].isdigit():
                j = i + 1
                while j < len(repl) and repl[j].isdigit():
                    j += 1
                pieces.append(("group", int(repl[i:j])))
                i = j
            else:
                raise JavaThrowable(IAE, "Illegal group reference")
        else:
            pieces.append(("lit", ch))
            i += 1

    def apply(m: re.Match[str]) -> str:
        out = []
        for kind, val in pieces:
            if kind == "lit":
                out.append(val)
            else:
                try:
                    g = m.group(val)
                except IndexError:
                    raise JavaThrowable(INDEX_OOB, f"No group {val}") from None
                out.append(g or "")
        return "".join(out)

    return apply


def _substring(s: str, begin: Any, end: Any = None) -> str:
    b = _i(begin)
    e = len(s) if end is None else _i(end)
    if b < 0 or e > len(s) or b > e:
        if end is None:
            raise JavaThrowable(STRING_INDEX_OOB, f"begin {b}, end {e}, length {len(s)}")
        raise JavaThrowable(STRING_INDEX_OOB, f"begin {b}, end {e}, length {len(s)}")
    return s[b:e]


def _char_at(s: str, idx: Any) -> JChar:
    i = _i(idx)
    if i < 0 or i >= len(s):
        raise JavaThrowable(STRING_INDEX_OOB, f"String index out of range: {i}")
    return JChar(s[i])


def _index_of(s: str, needle: Any, start: Any = 0) -> int:
    return s.find(_s(needle), max(0, _i(start)))


def _last_index_of(s: str, needle: Any) -> int:
    return s.rfind(_s(needle))


def _replace_all(s: str, regex: Any, repl: Any) -> str:
    from mockyard_emulators.spinnaker.spel.evaluator import java_regex

    return java_regex(_s(regex)).sub(java_replacement(_s(repl)), s)


def _replace_first(s: str, regex: Any, repl: Any) -> str:
    from mockyard_emulators.spinnaker.spel.evaluator import java_regex

    return java_regex(_s(regex)).sub(java_replacement(_s(repl)), s, count=1)


def _str_matches(s: str, regex: Any) -> bool:
    from mockyard_emulators.spinnaker.spel.evaluator import java_regex

    return java_regex(_s(regex)).fullmatch(s) is not None


def _compare_to(s: str, other: Any) -> int:
    o = _s(other)
    for a, b in zip(s, o, strict=False):
        if a != b:
            return ord(a) - ord(b)
    return len(s) - len(o)


def _equals(a: Any, b: Any) -> bool:
    from mockyard_emulators.spinnaker.spel.evaluator import java_equals

    return java_equals(a, b)


def _hash_code(v: Any) -> int:
    if isinstance(v, str):
        return java_hash(str(v))
    if isinstance(v, bool):
        return 1231 if v else 1237
    if isinstance(v, int):
        return java_hash(int(v))
    raise Unsupported(f"hashCode() of {java_class_name(v)} is not emulated")


STRING_METHODS: dict[str, dict[int, Impl]] = {
    "contains": {1: lambda s, x: _s(x) in s},
    "startsWith": {
        1: lambda s, x: s.startswith(_s(x)),
        2: lambda s, x, o: s.startswith(_s(x), _i(o)),
    },
    "endsWith": {1: lambda s, x: s.endswith(_s(x))},
    "toUpperCase": {0: lambda s: s.upper()},
    "toLowerCase": {0: lambda s: s.lower()},
    "trim": {0: java_trim},
    "strip": {0: lambda s: s.strip()},
    "isEmpty": {0: lambda s: len(s) == 0},
    "isBlank": {0: lambda s: s.strip() == ""},
    "length": {0: len},
    "split": {1: lambda s, r: java_split(s, _s(r)), 2: lambda s, r, n: java_split(s, _s(r), _i(n))},
    "replace": {2: lambda s, a, b: s.replace(_s(a), _s(b))},
    "replaceAll": {2: _replace_all},
    "replaceFirst": {2: _replace_first},
    "substring": {1: _substring, 2: _substring},
    "indexOf": {1: _index_of, 2: _index_of},
    "lastIndexOf": {1: _last_index_of},
    "charAt": {1: _char_at},
    "matches": {1: _str_matches},
    "concat": {1: lambda s, x: s + _s(x)},
    "equals": {1: _equals},
    "equalsIgnoreCase": {1: lambda s, x: isinstance(x, str) and s.lower() == str(x).lower()},
    "compareTo": {1: _compare_to},
    "toString": {0: lambda s: str(s)},
    "hashCode": {0: _hash_code},
}

# --------------------------------------------------------------------- collections


def _list_contains(lst: list[Any], x: Any) -> bool:
    return any(_equals(x, e) for e in lst)


def _list_index_of(lst: list[Any], x: Any) -> int:
    for i, e in enumerate(lst):
        if _equals(x, e):
            return i
    return -1


def _sub_list(lst: list[Any], a: Any, b: Any) -> list[Any]:
    lo, hi = _i(a), _i(b)
    if lo < 0 or hi > len(lst) or lo > hi:
        raise JavaThrowable(
            "java.lang.IndexOutOfBoundsException",
            f"fromIndex: {lo}, toIndex: {hi}, size: {len(lst)}",
        )
    return list(lst[lo:hi])


LIST_METHODS: dict[str, dict[int, Impl]] = {
    "size": {0: len},
    "isEmpty": {0: lambda x: len(x) == 0},
    "contains": {1: _list_contains},
    "indexOf": {1: _list_index_of},
    "subList": {2: _sub_list},
    "equals": {1: _equals},
    "toString": {0: java_to_string},
}


def _map_contains_key(m: Mapping[Any, Any], k: Any) -> bool:
    return any(_equals(k, key) for key in m)


MAP_METHODS: dict[str, dict[int, Impl]] = {
    "size": {0: len},
    "isEmpty": {0: lambda m: len(m) == 0},
    "containsKey": {1: _map_contains_key},
    "containsValue": {1: lambda m, v: any(_equals(v, x) for x in m.values())},
    "keySet": {0: lambda m: list(m.keys())},
    "values": {0: lambda m: list(m.values())},
    "entrySet": {0: lambda m: [JEntry(k, v) for k, v in m.items()]},
    "equals": {1: _equals},
    "toString": {0: java_to_string},
}

NUMBER_METHODS: dict[str, dict[int, Impl]] = {
    "toString": {0: java_to_string},
    "equals": {1: _equals},
    "hashCode": {0: _hash_code},
    "intValue": {0: lambda n: wrap_int(int(n)) if not isinstance(n, float) else _d2i(n, False)},
    "longValue": {
        0: lambda n: JLong(wrap_long(int(n)) if not isinstance(n, float) else _d2i(n, True))
    },
    "doubleValue": {0: float},
    "compareTo": {1: lambda n, o: _num_compare(n, o)},
}

BOOLEAN_METHODS: dict[str, dict[int, Impl]] = {
    "toString": {0: java_to_string},
    "equals": {1: _equals},
    "booleanValue": {0: bool},
    "hashCode": {0: _hash_code},
}

ENUM_METHODS: dict[str, dict[int, Impl]] = {
    "toString": {0: lambda e: e.name},
    "name": {0: lambda e: e.name},
    "ordinal": {0: lambda e: e.ordinal},
    "equals": {1: lambda e, o: e == o},
}

OBJECT_METHODS: dict[str, dict[int, Impl]] = {
    "toString": {0: java_to_string},
    "equals": {1: _equals},
}

#: JDK methods that exist but are not emulated (reported as unsupported, not "not found").
KNOWN_UNSUPPORTED = {
    "format",
    "chars",
    "codePointAt",
    "getBytes",
    "toCharArray",
    "intern",
    "stream",
    "forEach",
    "iterator",
    "toArray",
    "hashCode",
    "lines",
    "repeat",
    "regionMatches",
    "containsAll",
    "lastIndexOf",
    "compareToIgnoreCase",
    "describeConstable",
    "floatValue",
    "shortValue",
    "byteValue",
    "isNaN",
    "isInfinite",
    "getOrDefault",
    "get",
    "ancestors",
    "getParent",
    "mapTo",
    "getExecution",
}


def _d2i(d: float, long: bool) -> int:
    lo, hi = (-(2**63), 2**63 - 1) if long else (INT_MIN, INT_MAX)
    if d != d:
        return 0
    return max(lo, min(hi, int(d))) if not math.isinf(d) else (hi if d > 0 else lo)


def _num_compare(n: Any, o: Any) -> int:
    if not is_number(o) or java_class_name(o) != java_class_name(n):
        raise JavaThrowable("java.lang.ClassCastException", None)
    return (n > o) - (n < o)


def _table_for(target: Any) -> dict[str, dict[int, Impl]] | None:
    if isinstance(target, str) and not isinstance(target, JChar):
        return STRING_METHODS
    if isinstance(target, JArray):
        return OBJECT_METHODS
    if isinstance(target, list | tuple):
        return LIST_METHODS
    if isinstance(target, Mapping):
        return MAP_METHODS
    if isinstance(target, bool):
        return BOOLEAN_METHODS
    if is_number(target):
        return NUMBER_METHODS
    if isinstance(target, JEnum):
        return ENUM_METHODS
    if isinstance(target, JChar):
        return OBJECT_METHODS
    return None


def call_method(target: Any, name: str, args: list[Any]) -> tuple[bool, Any]:
    if isinstance(target, Bean):
        return _bean_method(target, name, args)
    table = _table_for(target)
    if table is not None:
        overloads = table.get(name)
        if overloads is not None and len(args) in overloads:
            return True, overloads[len(args)](target, *args)
    if name in ("getClass", "wait", "notify", "notifyAll"):
        return False, None
    if name in KNOWN_UNSUPPORTED and table is not None:
        if (table is LIST_METHODS or table is MAP_METHODS) and name in ("get", "getOrDefault"):
            return False, None  # return type Object: filtered by kork, so really "not found"
        raise Unsupported(f"method {name}() on {java_class_name(target)} is not emulated")
    return False, None


def _bean_method(bean: Bean, name: str, args: list[Any]) -> tuple[bool, Any]:
    if not args:
        for prefix in ("get", "is"):
            if name.startswith(prefix) and len(name) > len(prefix):
                prop = name[len(prefix)].lower() + name[len(prefix) + 1 :]
                if prop in bean.getters:
                    return True, bean.getters[prop]()
                if prop in bean.rejected:
                    return False, None
        if name == "toString":
            return True, java_to_string(bean)
    if name == "equals" and len(args) == 1:
        return True, bean is args[0]
    return False, None


# --------------------------------------------------------------------- static members


def _num_args(args: list[Any]) -> str:
    if not all(is_number(a) for a in args):
        return ""
    from mockyard_emulators.spinnaker.spel.evaluator import _num_kind

    kinds = {_num_kind(a) for a in args}
    for k in ("D", "F", "J"):
        if k in kinds:
            return k
    return "I"


def _make_num(kind: str, v: Any) -> Any:
    if kind == "D":
        return float(v)
    if kind == "F":
        return JFloat(v)
    if kind == "J":
        return JLong(v)
    return int(v)


def _math(name: str, args: list[Any]) -> tuple[bool, Any]:
    kind = _num_args(args)
    if not kind:
        return False, None
    if name in ("max", "min") and len(args) == 2:
        a, b = args
        if kind in ("D", "F"):
            fa, fb = float(a), float(b)
            if fa != fa or fb != fb:
                return True, _make_num(kind, math.nan)
            return True, _make_num(kind, max(fa, fb) if name == "max" else min(fa, fb))
        return True, _make_num(kind, max(int(a), int(b)) if name == "max" else min(int(a), int(b)))
    if len(args) == 1:
        (a,) = args
        if name == "abs":
            if kind in ("D", "F"):
                return True, _make_num(kind, abs(float(a)))
            return True, _make_num(
                kind, wrap_int(abs(int(a))) if kind == "I" else wrap_long(abs(int(a)))
            )
        if name in ("floor", "ceil", "sqrt", "log", "log10", "exp", "signum", "rint"):
            f = float(a)
            fn = {
                "floor": math.floor,
                "ceil": math.ceil,
                "sqrt": math.sqrt,
                "log": math.log,
                "log10": math.log10,
                "exp": math.exp,
            }.get(name)
            if name == "signum":
                return True, float((f > 0) - (f < 0))
            if name == "rint":
                return True, float(round(f))
            assert fn is not None
            try:
                return True, float(fn(f))
            except (ValueError, OverflowError):
                return True, math.nan if name != "exp" else math.inf
        if name == "round":
            if kind == "F":
                return True, _d2i(math.floor(float(a) + 0.5), False)
            return True, JLong(_d2i(math.floor(float(a) + 0.5), True))
    if name == "pow" and len(args) == 2:
        try:
            return True, math.pow(float(args[0]), float(args[1]))
        except (OverflowError, ValueError):
            return True, math.nan
    if name == "random":
        raise Unsupported("Math.random() is not deterministic")
    return False, None


def _value_of_string(args: list[Any]) -> tuple[bool, Any]:
    if len(args) != 1:
        return False, None
    return True, java_to_string(args[0])


def call_static(cls: str, name: str, args: list[Any]) -> tuple[bool, Any]:
    """Static method on an allowed type (``T(java.lang.Math).max(1, 2)``)."""
    if cls == "java.lang.Math":
        return _math(name, args)
    if cls == "java.lang.String":
        if name == "valueOf":
            return _value_of_string(args)
        if name == "join" and len(args) >= 2:
            items = args[1] if len(args) == 2 and isinstance(args[1], list | tuple) else args[1:]
            return True, _s(args[0]).join(java_to_string(i) for i in items)
        if name == "format":
            raise Unsupported("String.format is not emulated")
        return False, None
    if cls in ("java.lang.Integer", "java.lang.Long"):
        long = cls == "java.lang.Long"
        if name in ("valueOf", "parseInt", "parseLong") and len(args) == 1:
            if (name == "parseInt" and long) or (name == "parseLong" and not long):
                return False, None
            if is_number(args[0]) and name == "valueOf":
                return True, JLong(int(args[0])) if long else int(args[0])
            text = _s(args[0])
            if long:
                body = text[1:] if text[:1] in "+-" else text
                if not body or not body.isdigit() or not -(2**63) <= int(text) < 2**63:
                    raise JavaThrowable(
                        "java.lang.NumberFormatException", f'For input string: "{text}"'
                    )
                return True, JLong(int(text))
            return True, parse_int(text)
        if name == "toString" and len(args) == 1 and is_number(args[0]):
            return True, str(int(args[0]))
        return False, None
    if cls == "java.lang.Double":
        if name in ("valueOf", "parseDouble") and len(args) == 1:
            if is_number(args[0]):
                return True, float(args[0])
            try:
                return True, parse_java_double(_s(args[0]))
            except ValueError:
                raise JavaThrowable(
                    "java.lang.NumberFormatException", f'For input string: "{args[0]}"'
                ) from None
        return False, None
    if cls == "java.lang.Boolean":
        if name in ("valueOf", "parseBoolean") and len(args) == 1:
            a = args[0]
            if isinstance(a, bool):
                return True, a
            return True, isinstance(a, str) and a.lower() == "true"
        return False, None
    if cls == "java.net.URLEncoder" and name == "encode" and len(args) in (1, 2):
        return True, urllib.parse.quote_plus(_s(args[0]), safe="*-._")
    raise Unsupported(f"static {cls}.{name}() is not emulated")


def construct(cls: str, args: list[Any]) -> Any:
    """``new X(args)`` for an allowed type."""
    if cls == "java.lang.String":
        if not args:
            return ""
        if len(args) == 1 and isinstance(args[0], str):
            return str(args[0])
    if cls in ("java.lang.Integer", "java.lang.Long") and len(args) == 1:
        long = cls == "java.lang.Long"
        if is_number(args[0]) and not isinstance(args[0], float):
            return JLong(int(args[0])) if long else int(args[0])
        found, value = call_static(cls, "valueOf", [_s(args[0])])
        if found:
            return value
    if cls == "java.lang.Double" and len(args) == 1:
        return call_static(cls, "valueOf", args)[1]
    if cls == "java.lang.Boolean" and len(args) == 1:
        return call_static(cls, "valueOf", args)[1]
    raise Unsupported(f"constructor of {cls} with {len(args)} argument(s) is not emulated")
