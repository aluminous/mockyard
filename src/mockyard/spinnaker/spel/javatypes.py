"""Python stand-ins for the Java values SpEL works on.

Plain Python values map to Java as follows: ``str`` -> String, ``bool`` -> Boolean,
``int`` -> Integer (inside the 32-bit range), ``float`` -> Double, ``None`` -> null,
``dict`` -> LinkedHashMap, ``list`` -> ArrayList. The classes here cover the rest: Long, Float,
Character, arrays, the unmodifiable collections SpEL builds for constant inline lists/maps,
enums (``ExecutionStatus``), ``Class`` objects from ``T(...)``, map entries, and read-only beans
(the Orca execution, its stages, its trigger).
"""

from __future__ import annotations

import struct
from collections.abc import Callable, Iterable, Mapping
from typing import Any

INT_MIN = -(2**31)
INT_MAX = 2**31 - 1
LONG_MIN = -(2**63)
LONG_MAX = 2**63 - 1


def wrap_int(v: int) -> int:
    """Two's-complement wrap to 32 bits (Java int overflow)."""
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


def wrap_long(v: int) -> int:
    v &= 0xFFFFFFFFFFFFFFFF
    return v - 0x10000000000000000 if v & 0x8000000000000000 else v


class JLong(int):
    """java.lang.Long."""

    __slots__ = ()

    def __repr__(self) -> str:
        return f"JLong({int(self)})"


def to_float32(v: float) -> float:
    try:
        return struct.unpack("f", struct.pack("f", v))[0]
    except OverflowError:
        return float("inf") if v > 0 else float("-inf")


class JFloat(float):
    """java.lang.Float: the value is rounded to single precision on creation."""

    __slots__ = ()

    def __new__(cls, v: float) -> JFloat:
        return super().__new__(cls, to_float32(float(v)))

    def __repr__(self) -> str:
        return f"JFloat({float(self)!r})"


class JChar(str):
    """java.lang.Character (from String.charAt)."""

    __slots__ = ()


class JArray(list):
    """A Java array; ``component`` is the element class name (e.g. java.lang.String)."""

    __slots__ = ("component",)

    def __init__(self, items: Iterable[Any] = (), component: str = "java.lang.Object") -> None:
        super().__init__(items)
        self.component = component


class UnmodifiableList(list):
    """Collections.unmodifiableList, as SpEL builds for constant inline lists ``{1,2}``."""

    __slots__ = ()


class UnmodifiableMap(dict):
    """Collections.unmodifiableMap, as SpEL builds for constant inline maps ``{'a':1}``."""

    __slots__ = ()


class EmptyMap(dict):
    """Collections.EMPTY_MAP (Orca's default ``parameters``); immutable."""

    __slots__ = ()


class JHashMap(dict):
    """java.util.HashMap (selection results, Orca-transformed maps)."""

    __slots__ = ()


class JEnum:
    """A Java enum constant."""

    __slots__ = ("name", "java_class", "ordinal")

    def __init__(self, name: str, java_class: str, ordinal: int = 0) -> None:
        self.name = name
        self.java_class = java_class
        self.ordinal = ordinal

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, JEnum)
            and other.name == self.name
            and other.java_class == self.java_class
        )

    def __hash__(self) -> int:
        return hash((self.name, self.java_class))

    def __repr__(self) -> str:
        return f"JEnum({self.java_class}.{self.name})"


EXECUTION_STATUS_CLASS = "com.netflix.spinnaker.orca.api.pipeline.models.ExecutionStatus"
EXECUTION_STATUSES = [
    "NOT_STARTED",
    "RUNNING",
    "PAUSED",
    "SUSPENDED",
    "SUCCEEDED",
    "FAILED_CONTINUE",
    "TERMINAL",
    "CANCELED",
    "REDIRECT",
    "STOPPED",
    "BUFFERED",
    "SKIPPED",
]


def execution_status(name: Any) -> Any:
    """Wrap an ExecutionStatus name (``None`` stays ``None``)."""
    if name is None or isinstance(name, JEnum):
        return name
    s = str(name)
    ordinal = EXECUTION_STATUSES.index(s) if s in EXECUTION_STATUSES else -1
    return JEnum(s, EXECUTION_STATUS_CLASS, ordinal)


class JClass:
    """A java.lang.Class value produced by ``T(...)``."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __eq__(self, other: object) -> bool:
        return isinstance(other, JClass) and other.name == self.name

    def __hash__(self) -> int:
        return hash(self.name)

    def __repr__(self) -> str:
        return f"JClass({self.name})"


class JEntry:
    """A Map.Entry, the ``#this`` of a selection/projection over a map."""

    __slots__ = ("key", "value")

    def __init__(self, key: Any, value: Any) -> None:
        self.key = key
        self.value = value


class Bean:
    """A read-only Java bean with an explicit getter table.

    ``getters`` maps a property name to a zero-argument callable; ``rejected`` maps property
    names whose getter exists but whose return type kork's ``ReturnTypeRestrictor`` refuses to the
    Java class name of that return type. ``plain`` is the JSON form used when the bean leaves the
    evaluator (Jackson serialisation of the object).
    """

    __slots__ = ("java_class", "getters", "rejected", "plain", "source")

    def __init__(
        self,
        java_class: str,
        getters: Mapping[str, Callable[[], Any]],
        rejected: Mapping[str, str] | None = None,
        plain: Callable[[], Any] | None = None,
        source: Any = None,
    ) -> None:
        self.java_class = java_class
        self.getters = dict(getters)
        self.rejected = dict(rejected or {})
        self.plain = plain
        self.source = source

    def __repr__(self) -> str:
        return f"Bean({self.java_class})"


# java.lang class names of the plain Python values.
def java_class_name(v: Any) -> str:
    """Runtime class name as ``getClass().getName()`` returns it."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "java.lang.Boolean"
    if isinstance(v, JLong):
        return "java.lang.Long"
    if isinstance(v, int):
        return "java.lang.Integer" if INT_MIN <= v <= INT_MAX else "java.lang.Long"
    if isinstance(v, JFloat):
        return "java.lang.Float"
    if isinstance(v, float):
        return "java.lang.Double"
    if isinstance(v, JChar):
        return "java.lang.Character"
    if isinstance(v, str):
        return "java.lang.String"
    if isinstance(v, JArray):
        return "[L" + v.component + ";"
    if isinstance(v, UnmodifiableList):
        return "java.util.Collections$UnmodifiableRandomAccessList"
    if isinstance(v, list | tuple):
        return "java.util.ArrayList"
    if isinstance(v, UnmodifiableMap):
        return "java.util.Collections$UnmodifiableMap"
    if isinstance(v, EmptyMap):
        return "java.util.Collections$EmptyMap"
    if isinstance(v, JHashMap):
        return "java.util.HashMap"
    if isinstance(v, Mapping):
        return getattr(v, "java_class", "java.util.LinkedHashMap")
    if isinstance(v, JEnum):
        return v.java_class
    if isinstance(v, JClass):
        return "java.lang.Class"
    if isinstance(v, JEntry):
        return "java.util.LinkedHashMap$Entry"
    if isinstance(v, Bean):
        return v.java_class
    return "java.lang.Object"


def type_descriptor(v: Any) -> str:
    """``TypeDescriptor.forObject(v).toString()`` (generic collections print ``<?>``)."""
    name = java_class_name(v)
    if isinstance(v, JArray):
        return v.component + "[]"
    if isinstance(v, Mapping):
        return name + "<?, ?>"
    if isinstance(v, list | tuple):
        return name + "<?>"
    return name


def is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def is_map(v: Any) -> bool:
    return isinstance(v, Mapping)


def is_list(v: Any) -> bool:
    return isinstance(v, list | tuple)


def from_json(v: Any) -> Any:
    """Type a JSON-decoded value as Jackson would (ints beyond 32 bits become Long)."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int) and not isinstance(v, JLong) and not INT_MIN <= v <= INT_MAX:
        return JLong(v)
    return v


def to_plain(v: Any, *, keep_beans: bool = False, _stack: tuple[int, ...] = ()) -> Any:
    """Convert an evaluator value to JSON-compatible Python, as Jackson would write it.

    Long/Float/enums/arrays/unmodifiable collections become plain values. Beans (execution,
    stages, trigger) become their JSON form, unless ``keep_beans``: Orca keeps such results as
    live Java objects in the stage context and only serialises them when it stores the
    stage, so evaluation passes keep them too. A bean met again inside its own JSON is written
    as its ``id`` (``@JsonIdentityInfo`` on StageExecutionImpl).
    """
    from mockyard.spinnaker.spel.render import float_to_string  # local: avoid import cycle

    def rec(x: Any) -> Any:
        return to_plain(x, keep_beans=keep_beans, _stack=_stack)

    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, str):
        return str(v) if type(v) is not str else v
    if isinstance(v, JLong):
        return int(v)
    if isinstance(v, JFloat):
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return f
        return float(float_to_string(f))
    if isinstance(v, int | float):
        return v
    if isinstance(v, Mapping):
        if id(v) in _stack:
            return None
        inner = (*_stack, id(v))
        return {
            (k if isinstance(k, str) else str(to_plain(k))): to_plain(
                x, keep_beans=keep_beans, _stack=inner
            )
            for k, x in v.items()
        }
    if isinstance(v, list | tuple):
        if id(v) in _stack:
            return None
        inner = (*_stack, id(v))
        return [to_plain(x, keep_beans=keep_beans, _stack=inner) for x in v]
    if isinstance(v, JEnum):
        return v.name
    if isinstance(v, JClass):
        return v.name
    if isinstance(v, JEntry):
        return {str(rec(v.key)): rec(v.value)}
    if isinstance(v, Bean):
        if keep_beans:
            return v
        if id(v) in _stack:
            ident = v.getters.get("id")
            return ident() if ident is not None else None
        plain = v.plain() if v.plain is not None else {}
        return to_plain(plain, keep_beans=False, _stack=(*_stack, id(v)))
    return v
