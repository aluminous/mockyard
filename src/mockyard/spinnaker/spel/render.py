"""Java-faithful text rendering of values, in one place.

Two different routes turn a value into text in Orca and they disagree:

* ``String.valueOf(x)`` / ``x.toString()`` (string concatenation with a non-convertible
  operand, ``.toString()`` calls, ``Set.toString`` in summary texts): maps print as
  ``{a=1, b=two}``, lists as ``[1, 2]``, doubles as ``2.5`` / ``1.0E10``.
* Spring's ``DefaultConversionService`` to ``String`` (every ``${...}`` inside a larger string,
  ``String`` function arguments, ``'text' + list``): lists and arrays join with ``,`` (``1,2``),
  enums give their name, and maps (and beans) have **no converter**: the conversion fails.

Also here: ``String.hashCode`` and ``HashMap`` iteration order, needed because Orca stores
transformed maps in ``java.util.HashMap`` and prints ``Set`` values in hash order.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from mockyard.spinnaker.spel.errors import (
    CONVERSION_FAILED,
    CONVERTER_NOT_FOUND,
    IAE,
    NFE,
    JavaThrowable,
)
from mockyard.spinnaker.spel.javatypes import (
    INT_MAX,
    INT_MIN,
    LONG_MAX,
    LONG_MIN,
    Bean,
    JArray,
    JChar,
    JClass,
    JEntry,
    JEnum,
    JFloat,
    JLong,
    is_number,
    to_float32,
    type_descriptor,
    wrap_int,
)

# --------------------------------------------------------------------------- numbers


def _decimal_digits(text: str) -> tuple[str, int]:
    """Digits (no leading/trailing zeros) and point position for a positive decimal string."""
    sign, digits, exp = Decimal(text).as_tuple()
    ds = "".join(str(d) for d in digits)
    stripped = ds.rstrip("0")
    exp += len(ds) - len(stripped)  # type: ignore[operator]
    ds = stripped.lstrip("0") or "0"
    return ds, len(ds) + int(exp)


def _java_fp_format(neg: bool, digits: str, point: int, magnitude: float) -> str:
    sign = "-" if neg else ""
    if 1e-3 <= magnitude < 1e7:
        if point <= 0:
            return f"{sign}0.{'0' * (-point)}{digits}"
        whole = digits[:point].ljust(point, "0")
        frac = digits[point:] or "0"
        return f"{sign}{whole}.{frac}"
    mant = digits[0] + "." + (digits[1:] or "0")
    return f"{sign}{mant}E{point - 1}"


def double_to_string(d: float) -> str:
    """``Double.toString`` (shortest round-trip digits)."""
    if d != d:
        return "NaN"
    if math.isinf(d):
        return "Infinity" if d > 0 else "-Infinity"
    if d == 0:
        return "-0.0" if math.copysign(1.0, d) < 0 else "0.0"
    a = abs(d)
    digits, point = _decimal_digits(repr(a))
    return _java_fp_format(d < 0, digits, point, a)


def float_to_string(f: float) -> str:
    """``Float.toString`` (shortest digits that round-trip through single precision)."""
    f = to_float32(f)
    if f != f:
        return "NaN"
    if math.isinf(f):
        return "Infinity" if f > 0 else "-Infinity"
    if f == 0:
        return "-0.0" if math.copysign(1.0, f) < 0 else "0.0"
    a = abs(f)
    text = repr(a)
    for p in range(1, 10):
        cand = f"{a:.{p - 1}e}"
        if to_float32(float(cand)) == a:
            text = cand
            break
    digits, point = _decimal_digits(text)
    return _java_fp_format(f < 0, digits, point, a)


# --------------------------------------------------------------------------- toString


def java_to_string(v: Any, _seen: tuple[int, ...] = ()) -> str:
    """``String.valueOf(v)``."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, JFloat):
        return float_to_string(v)
    if isinstance(v, float):
        return double_to_string(v)
    if isinstance(v, int):
        return str(int(v))
    if isinstance(v, str):
        return str(v)
    if isinstance(v, JArray):
        return f"[L{v.component};@{java_identity_hash(v):x}"
    if isinstance(v, Mapping):
        if id(v) in _seen:
            return "(this Map)"
        seen = (*_seen, id(v))
        return (
            "{"
            + ", ".join(
                f"{java_to_string(k, seen)}={java_to_string(x, seen)}" for k, x in v.items()
            )
            + "}"
        )
    if isinstance(v, list | tuple):
        if id(v) in _seen:
            return "(this Collection)"
        seen = (*_seen, id(v))
        return "[" + ", ".join(java_to_string(x, seen) for x in v) + "]"
    if isinstance(v, JEnum):
        return v.name
    if isinstance(v, JClass):
        return "class " + v.name
    if isinstance(v, JEntry):
        return f"{java_to_string(v.key, _seen)}={java_to_string(v.value, _seen)}"
    if isinstance(v, Bean):
        return f"{v.java_class}@{java_identity_hash(v):x}"
    return str(v)


def java_identity_hash(v: Any) -> int:
    """Stand-in for ``System.identityHashCode`` (random in a JVM); stable per object here."""
    return java_string_hash(type_descriptor(v) + str(id(v))) & 0x7FFFFFFF


# --------------------------------------------------------------------------- conversion


def converter_not_found(v: Any, target: str) -> JavaThrowable:
    return JavaThrowable(
        CONVERTER_NOT_FOUND,
        f"No converter found capable of converting from type [{type_descriptor(v)}] to type "
        f"[{target}]",
    )


def _conversion_failed(v: Any, target: str, cause: JavaThrowable) -> JavaThrowable:
    return JavaThrowable(
        CONVERSION_FAILED,
        f"Failed to convert from type [{type_descriptor(v)}] to type [{target}] for value "
        f"'{java_to_string(v)}'; nested exception is {cause.java_type}: {cause.message}",
        cause,
    )


def convert_to_string(v: Any) -> str | None:
    """``DefaultConversionService.convert(v, String.class)``; raises :class:`JavaThrowable`."""
    if v is None:
        return None
    if isinstance(v, str):
        return str(v)
    if isinstance(v, bool) or is_number(v):
        return java_to_string(v)
    if isinstance(v, JEnum):
        return v.name
    if isinstance(v, list | tuple):
        parts = []
        for item in v:
            try:
                parts.append(java_to_string(convert_to_string(item)))
            except JavaThrowable as e:
                raise _conversion_failed(v, "java.lang.String", e) from None
        return ",".join(parts)
    raise converter_not_found(v, "java.lang.String")


_TRUE = {"true", "on", "yes", "1"}
_FALSE = {"false", "off", "no", "0"}


def convert_to_boolean(v: Any) -> bool | None:
    """Conversion to ``java.lang.Boolean`` (``StringToBooleanConverter`` for strings)."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = java_trim(v)
        if s == "":
            return None
        if s.lower() in _TRUE:
            return True
        if s.lower() in _FALSE:
            return False
        raise _conversion_failed(
            v, "java.lang.Boolean", JavaThrowable(IAE, f"Invalid boolean value '{v}'")
        )
    raise converter_not_found(v, "java.lang.Boolean")


_NUMBER_TARGETS = {
    "java.lang.Integer": (INT_MIN, INT_MAX),
    "java.lang.Long": (LONG_MIN, LONG_MAX),
}


def convert_to_number(v: Any, target: str) -> Any:
    """Conversion to Integer / Long / Double / Float (Spring ``NumberUtils`` rules)."""
    if v is None:
        return None
    if isinstance(v, bool):
        raise converter_not_found(v, target)
    if is_number(v):
        if target in _NUMBER_TARGETS:
            lo, hi = _NUMBER_TARGETS[target]
            n = _trunc(v)
            if n < lo or n > hi:
                raise _conversion_failed(
                    v,
                    target,
                    JavaThrowable(
                        IAE,
                        f"Could not convert number [{java_to_string(v)}] of type "
                        f"[{type_descriptor(v)}] to target class [{target}]: overflow",
                    ),
                )
            return JLong(n) if target == "java.lang.Long" else n
        return JFloat(float(v)) if target == "java.lang.Float" else float(v)
    if isinstance(v, str):
        s = java_trim(v)
        if s == "":
            return None
        try:
            return _parse_number(s, target)
        except JavaThrowable as e:
            raise _conversion_failed(v, target, e) from None
    raise converter_not_found(v, target)


def _trunc(v: Any) -> int:
    if isinstance(v, float):
        if v != v:
            return 0
        if math.isinf(v):
            return LONG_MAX if v > 0 else LONG_MIN
        return int(v)
    return int(v)


def _parse_number(s: str, target: str) -> Any:
    if target in _NUMBER_TARGETS:
        neg = s.startswith("-")
        body = s[1:] if s[:1] in "+-" else s
        radix = 10
        if body[:2].lower() == "0x":
            body, radix = body[2:], 16
        elif body.startswith("#"):
            body, radix = body[1:], 16
        elif body.startswith("0") and len(body) > 1:
            body, radix = body[1:], 8
        try:
            if not body or not all(c.isascii() and c.isalnum() for c in body):
                raise ValueError
            n = int(body, radix)
        except ValueError:
            raise JavaThrowable(NFE, f'For input string: "{s}"') from None
        n = -n if neg else n
        lo, hi = _NUMBER_TARGETS[target]
        if n < lo or n > hi:
            raise JavaThrowable(NFE, f'For input string: "{s}"')
        return JLong(n) if target == "java.lang.Long" else n
    try:
        f = parse_java_double(s)
    except ValueError:
        raise JavaThrowable(NFE, f'For input string: "{s}"') from None
    return JFloat(f) if target == "java.lang.Float" else f


def parse_int(s: str) -> int:
    """``Integer.valueOf(String)``: decimal only, optional sign; NumberFormatException text."""
    if s is None:
        raise JavaThrowable(NFE, "null")
    body = s[1:] if s[:1] in "+-" else s
    if not body or not all("0" <= c <= "9" for c in body):
        raise JavaThrowable(NFE, f'For input string: "{s}"')
    n = int(s)
    if n < INT_MIN or n > INT_MAX:
        raise JavaThrowable(NFE, f'For input string: "{s}"')
    return n


def parse_java_double(s: str) -> float:
    """``Double.valueOf`` / ``Float.valueOf`` text (trimmed; suffixes d/f allowed)."""
    t = java_trim(s)
    if t and t[-1] in "dDfF" and not t.lower().endswith("infinity"):
        t = t[:-1]
    if t in ("NaN", "+NaN", "-NaN"):
        return float("nan")
    if t.lstrip("+-") == "Infinity":
        return float("-inf") if t.startswith("-") else float("inf")
    if not t or any(c not in "0123456789+-.eE" for c in t):
        raise ValueError(s)
    return float(t)


# --------------------------------------------------------------------------- hashing


def java_string_hash(s: str) -> int:
    """``String.hashCode`` over UTF-16 code units."""
    h = 0
    data = s.encode("utf-16-le", "surrogatepass")
    for i in range(0, len(data), 2):
        h = (31 * h + (data[i] | (data[i + 1] << 8))) & 0xFFFFFFFF
    return wrap_int(h)


def java_hash(v: Any) -> int:
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1231 if v else 1237
    if isinstance(v, str):
        return java_string_hash(v)
    if isinstance(v, int):
        return wrap_int(v ^ (v >> 32)) if not INT_MIN <= v <= INT_MAX else int(v)
    return wrap_int(hash(v))


def hashmap_order(keys: Iterable[Any]) -> list[Any]:
    """Iteration order of a ``java.util.HashMap`` filled by ``put`` in the given order.

    Default capacity 16, load factor 0.75, resizes keep bucket order; treeified bins (8+
    colliding keys) are not modelled.
    """
    ks = list(dict.fromkeys(keys))
    cap = 16
    while len(ks) > cap * 0.75:
        cap *= 2

    def bucket(k: Any) -> int:
        h = java_hash(k) & 0xFFFFFFFF
        return (h ^ (h >> 16)) & (cap - 1)

    return [k for _, _, k in sorted((bucket(k), i, k) for i, k in enumerate(ks))]


def hashset_to_string(items: Iterable[str]) -> str:
    """``HashSet<String>.toString()``."""
    return "[" + ", ".join(hashmap_order(items)) + "]"


# --------------------------------------------------------------------------- strings


def java_trim(s: str) -> str:
    """``String.trim``: strips code points <= U+0020 only."""
    start, end = 0, len(s)
    while start < end and s[start] <= " ":
        start += 1
    while end > start and s[end - 1] <= " ":
        end -= 1
    return s[start:end]


def char_text(v: Any) -> str:
    return str(v) if isinstance(v, JChar) else java_to_string(v)
