"""Evaluates a parsed SpEL AST with Spring 5.2.9 / kork 7.99.1 semantics.

Covers the evaluation context Orca builds (``ExpressionsSupport.buildEvaluationContext``):
``MapPropertyAccessor(allowUnknownKeys=true)`` (missing map keys read as ``null``), the
``FilteredPropertyAccessor`` / ``FilteredMethodResolver`` return-type allow-list, the
``AllowListTypeLocator`` for ``T(...)`` and ``new``, and registered helper functions.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any

from mockyard_emulators.spinnaker.spel import ast
from mockyard_emulators.spinnaker.spel.errors import (
    ARITHMETIC,
    CCE,
    IAE,
    INDEX_OOB,
    NPE,
    PATTERN_SYNTAX,
    STRING_INDEX_OOB,
    UOE,
    JavaThrowable,
    Unsupported,
    spel_error,
)
from mockyard_emulators.spinnaker.spel.javatypes import (
    INT_MAX,
    INT_MIN,
    Bean,
    EmptyMap,
    JArray,
    JChar,
    JClass,
    JEntry,
    JEnum,
    JFloat,
    JHashMap,
    JLong,
    UnmodifiableList,
    UnmodifiableMap,
    from_json,
    is_number,
    java_class_name,
    type_descriptor,
    wrap_int,
    wrap_long,
)
from mockyard_emulators.spinnaker.spel.methods import call_method, call_static, construct
from mockyard_emulators.spinnaker.spel.render import (
    convert_to_boolean,
    convert_to_number,
    convert_to_string,
    converter_not_found,
    java_to_string,
)

# ------------------------------------------------------------------ type locator (kork allow-list)

#: InstantiationTypeRestrictor: the only types ``T(...)`` and ``new`` may name.
ALLOWED_TYPES = {
    "java.lang.String",
    "java.util.Date",
    "java.lang.Integer",
    "java.lang.Long",
    "java.lang.Double",
    "java.lang.Byte",
    "java.text.SimpleDateFormat",
    "java.lang.Math",
    "java.util.Random",
    "java.util.UUID",
    "java.lang.Boolean",
    "java.time.LocalDate",
    "java.time.LocalDateTime",
    "java.time.DayOfWeek",
    "java.time.Instant",
    "java.time.temporal.ChronoUnit",
    "java.net.URLEncoder",
}

#: JDK types known to exist (so a refusal is ``EL1021E``, not ``EL1005E``).
KNOWN_JDK_TYPES = {
    "java.lang.Runtime",
    "java.lang.System",
    "java.lang.Thread",
    "java.lang.ProcessBuilder",
    "java.lang.Process",
    "java.lang.Class",
    "java.lang.ClassLoader",
    "java.lang.Object",
    "java.lang.Float",
    "java.lang.Short",
    "java.lang.Character",
    "java.lang.Number",
    "java.lang.StringBuilder",
    "java.lang.StringBuffer",
    "java.lang.Enum",
    "java.lang.Void",
    "java.lang.reflect.Method",
    "java.io.File",
    "java.nio.file.Files",
    "java.nio.file.Paths",
    "java.util.ArrayList",
    "java.util.HashMap",
    "java.util.LinkedHashMap",
    "java.util.List",
    "java.util.Map",
    "java.util.Set",
    "java.util.HashSet",
    "java.util.Arrays",
    "java.util.Collections",
    "java.util.Objects",
    "java.util.Optional",
    "java.util.TreeMap",
    "java.util.LinkedList",
    "java.util.Base64",
    "java.util.regex.Pattern",
    "java.math.BigDecimal",
    "java.math.BigInteger",
    "java.net.URL",
    "java.net.URI",
    "java.net.URLDecoder",
    "java.time.Duration",
    "java.time.ZonedDateTime",
    "java.time.format.DateTimeFormatter",
    "java.time.ZoneId",
}


def resolve_type_name(name: str) -> str:
    """``StandardTypeLocator``: unqualified names are tried in ``java.lang``."""
    if "." not in name:
        return "java.lang." + name
    return name


def find_type(name: str) -> JClass:
    full = resolve_type_name(name)
    if full in ALLOWED_TYPES:
        return JClass(full)
    if full in KNOWN_JDK_TYPES or name in KNOWN_JDK_TYPES:
        # AllowListTypeLocator: SpelEvaluationException(EXCEPTION_DURING_PROPERTY_READ, typeName)
        raise spel_error("EXCEPTION_DURING_PROPERTY_READ", name)
    raise Unsupported(f"type {name!r} is outside the emulator's known JDK types")


# ------------------------------------------------------------------ helper function definitions


@dataclass(frozen=True)
class FunctionSpec:
    """A registered SpEL function: parameter Java types and the implementation.

    Parameter types: ``"String"``, ``"Object"``, ``"PipelineExecution"``; ``varargs`` makes the
    last parameter a ``String...``.
    """

    name: str
    params: tuple[str, ...]
    impl: Callable[..., Any]
    varargs: bool = False

    def __call__(self, *args: Any) -> Any:
        return self.impl(*args)


class HelperError(JavaThrowable):
    """``SpelHelperFunctionException`` raised from inside a helper function."""

    def __init__(self, message: str | None, cause: JavaThrowable | None = None) -> None:
        super().__init__(
            "com.netflix.spinnaker.kork.expressions.SpelHelperFunctionException", message, cause
        )


PIPELINE_EXECUTION_CLASS = "com.netflix.spinnaker.orca.api.pipeline.models.PipelineExecution"

# ------------------------------------------------------------------ evaluation state


@dataclass
class State:
    root: Any
    functions: Mapping[str, FunctionSpec]
    allow_assignment: bool = True
    active: list[Any] = field(default_factory=list)
    scope_roots: list[Any] = field(default_factory=list)
    scopes: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.active = [self.root]
        self.scope_roots = [self.root]
        self.scopes = [{}]

    @property
    def this(self) -> Any:
        return self.active[-1]


def spel_convert(value: Any, target: str) -> Any:
    """``TypeConverter.convertValue`` wrapped as SpEL does (EL1001E on failure)."""
    try:
        if target == "java.lang.String":
            return convert_to_string(value)
        if target == "java.lang.Boolean":
            return convert_to_boolean(value)
        return convert_to_number(value, target)
    except JavaThrowable as e:
        raise spel_error("TYPE_CONVERSION_ERROR", type_descriptor(value), target, cause=e) from None


def _boolean_operand(value: Any) -> bool:
    b = value if isinstance(value, bool) else spel_convert(value, "java.lang.Boolean")
    if b is None:
        raise spel_error("TYPE_CONVERSION_ERROR", "null", "boolean")
    return bool(b)


def _num_kind(v: Any) -> str:
    if isinstance(v, JFloat):
        return "F"
    if isinstance(v, float):
        return "D"
    if isinstance(v, JLong) or not INT_MIN <= v <= INT_MAX:
        return "J"
    return "I"


def _common_kind(a: Any, b: Any) -> str:
    ka, kb = _num_kind(a), _num_kind(b)
    for k in ("D", "F", "J"):
        if k in (ka, kb):
            return k
    return "I"


def _make(kind: str, v: Any) -> Any:
    if kind == "D":
        return float(v)
    if kind == "F":
        return JFloat(v)
    if kind == "J":
        return JLong(wrap_long(int(v)))
    return wrap_int(int(v))


def _float_div(a: float, b: float) -> float:
    try:
        return a / b
    except ZeroDivisionError:
        if a == 0 or a != a:
            return math.nan
        return math.copysign(math.inf, a) * math.copysign(1.0, b)


def _java_idiv(a: int, b: int) -> int:
    if b == 0:
        raise JavaThrowable(ARITHMETIC, "/ by zero")
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _java_irem(a: int, b: int) -> int:
    if b == 0:
        raise JavaThrowable(ARITHMETIC, "/ by zero")
    return a - b * _java_idiv(a, b)


def _java_d2i(d: float, long: bool) -> int:
    lo, hi = (-(2**63), 2**63 - 1) if long else (INT_MIN, INT_MAX)
    if d != d:
        return 0
    if d >= hi:
        return hi
    if d <= lo:
        return lo
    return int(d)


def _operate_error(op: str, left: Any, right: Any) -> JavaThrowable:
    return spel_error(
        "OPERATOR_NOT_SUPPORTED_BETWEEN_TYPES", op, java_class_name(left), java_class_name(right)
    )


def _cast_message(value: Any, target: str) -> str:
    src = java_class_name(value)
    return (
        f"class {src} cannot be cast to class {target} ({src} and {target} are in module "
        "java.base of loader 'bootstrap')"
    )


def java_compare(left: Any, right: Any) -> int:
    """``StandardTypeComparator.compare``."""
    if left is None:
        return 0 if right is None else -1
    if right is None:
        return 1
    if is_number(left) and is_number(right):
        a, b = left, right
        if _common_kind(a, b) in ("D", "F"):
            a, b = float(a), float(b)
            if a != a or b != b:  # Double.compare: NaN is greater than everything
                return (a != a) - (b != b)
        return (a > b) - (a < b)
    lc, rc = java_class_name(left), java_class_name(right)
    if isinstance(left, str) and not isinstance(left, JChar):
        if isinstance(right, str) and not isinstance(right, JChar):
            return (left > right) - (left < right)
        raise spel_error(
            "NOT_COMPARABLE",
            "class " + lc,
            "class " + rc,
            cause=JavaThrowable(CCE, _cast_message(right, "java.lang.String")),
        )
    if isinstance(left, bool):
        if isinstance(right, bool):
            return int(left) - int(right)
        raise spel_error(
            "NOT_COMPARABLE",
            "class " + lc,
            "class " + rc,
            cause=JavaThrowable(CCE, _cast_message(right, "java.lang.Boolean")),
        )
    if isinstance(left, JChar):
        if isinstance(right, JChar):
            return ord(left) - ord(right)
        raise spel_error(
            "NOT_COMPARABLE",
            "class " + lc,
            "class " + rc,
            cause=JavaThrowable(CCE, _cast_message(right, "java.lang.Character")),
        )
    if is_number(left):
        raise spel_error(
            "NOT_COMPARABLE",
            "class " + lc,
            "class " + rc,
            cause=JavaThrowable(CCE, _cast_message(right, lc)),
        )
    if isinstance(left, JEnum):
        if isinstance(right, JEnum) and right.java_class == left.java_class:
            return left.ordinal - right.ordinal
        cause = (
            JavaThrowable(CCE, None)
            if isinstance(right, JEnum)
            else JavaThrowable(CCE, _cast_message(right, "java.lang.Enum"))
        )
        raise spel_error("NOT_COMPARABLE", "class " + lc, "class " + rc, cause=cause)
    raise spel_error("NOT_COMPARABLE", "class " + lc, "class " + rc)


def java_equals(a: Any, b: Any) -> bool:
    """``Object.equals`` with Java's class-sensitive semantics."""
    if a is None or b is None:
        return a is None and b is None
    if is_number(a) or is_number(b):
        if not (is_number(a) and is_number(b)) or java_class_name(a) != java_class_name(b):
            return False
        if isinstance(a, float):
            fa, fb = float(a), float(b)
            if fa != fa and fb != fb:
                return True
            return fa == fb and math.copysign(1, fa) == math.copysign(1, fb)
        return int(a) == int(b)
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, str) or isinstance(b, str):
        return (
            isinstance(a, str)
            and isinstance(b, str)
            and isinstance(a, JChar) == isinstance(b, JChar)
            and str(a) == str(b)
        )
    if isinstance(a, JArray) or isinstance(b, JArray):
        return a is b
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if len(a) != len(b):
            return False
        for k, v in a.items():
            if k not in b or not java_equals(from_json(v), from_json(b[k])):
                return False
        return True
    if isinstance(a, list | tuple) and isinstance(b, list | tuple):
        return len(a) == len(b) and all(
            java_equals(from_json(x), from_json(y)) for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, JEnum | JClass):
        return a == b
    return a is b


def equality_check(left: Any, right: Any) -> bool:
    """``Operator.equalityCheck``."""
    if is_number(left) and is_number(right):
        if _common_kind(left, right) in ("D", "F"):
            return float(left) == float(right)
        return int(left) == int(right)
    if (
        isinstance(left, str)
        and not isinstance(left, JChar)
        and isinstance(right, str)
        and not isinstance(right, JChar)
    ):
        return str(left) == str(right)
    if isinstance(left, bool) and isinstance(right, bool):
        return left == right
    return java_equals(left, right)


def _method_sig(name: str, args: list[Any]) -> str:
    """``FormatHelper.formatMethodForMessage``."""
    return (
        name
        + "("
        + ",".join(
            "null"
            if a is None
            else (a.component + "[]" if isinstance(a, JArray) else java_class_name(a))
            for a in args
        )
        + ")"
    )


# ------------------------------------------------------------------ property access

_STRING_GETTERS = {"empty", "blank"}
_ENUM_GETTERS_UNSUPPORTED = {"complete", "halt", "successful", "failure"}


def _target_class(target: Any) -> str:
    return target.name if isinstance(target, JClass) else java_class_name(target)


def read_property(target: Any, name: str) -> Any:
    """Property read on a non-null, non-map target (FilteredPropertyAccessor)."""
    if isinstance(target, JArray) and name == "length":
        return len(target)
    if isinstance(target, Bean):
        if name in target.getters:
            return target.getters[name]()
        if name in target.rejected:
            raise _getter_rejected(name, target.rejected[name])
        raise _getter_missing(name, target.java_class)
    if name == "class":
        raise _getter_rejected(name, "java.lang.Class")
    if isinstance(target, JEntry) and name in ("key", "value"):
        raise _getter_rejected(name, "java.lang.Object")
    if isinstance(target, str) and not isinstance(target, JChar) and name in _STRING_GETTERS:
        return len(target) == 0 if name == "empty" else str(target).strip() == ""
    if isinstance(target, str) and name == "bytes":
        raise Unsupported("String.getBytes() (byte[]) is not emulated")
    if isinstance(target, list | tuple) and not isinstance(target, JArray) and name == "empty":
        return len(target) == 0
    if isinstance(target, JEnum) and name in _ENUM_GETTERS_UNSUPPORTED:
        raise Unsupported(f"enum property {name!r} is not emulated")
    if isinstance(target, JEnum) and name == "declaringClass":
        raise _getter_rejected(name, "java.lang.Class")
    raise _getter_missing(name, _target_class(target))


def _getter_missing(name: str, cls: str) -> JavaThrowable:
    iae = JavaThrowable(IAE, f"requested getter {name} not found on type class {cls}")
    return spel_error("EXCEPTION_DURING_PROPERTY_READ", name, iae.message, cause=iae)


def _getter_rejected(name: str, return_type: str) -> JavaThrowable:
    iae = JavaThrowable(
        IAE,
        f"found getter for requested {name} but rejected due to return type class {return_type}",
    )
    return spel_error("EXCEPTION_DURING_PROPERTY_READ", name, iae.message, cause=iae)


def map_get(m: Mapping[str, Any], key: Any) -> Any:
    try:
        return from_json(m.get(key))
    except TypeError:
        return None


# ------------------------------------------------------------------ evaluator


class Evaluator:
    def __init__(self, state: State) -> None:
        self.s = state

    def value(self, node: ast.Node) -> Any:
        method = getattr(self, "_" + type(node).__name__)
        return method(node)

    # literals and references -------------------------------------------------
    def _Lit(self, n: ast.Lit) -> Any:
        return n.value

    def _NullLit(self, n: ast.NullLit) -> Any:
        return None

    def _PropRef(self, n: ast.PropRef) -> Any:
        target = self.s.this
        if target is None:
            if n.null_safe:
                return None
            raise spel_error("PROPERTY_OR_FIELD_NOT_READABLE_ON_NULL", n.name)
        if isinstance(target, Mapping):
            return map_get(target, n.name)
        return from_json(read_property(target, n.name))

    def _VarRef(self, n: ast.VarRef) -> Any:
        if n.name == "this":
            return self.s.this
        if n.name == "root":
            return self.s.root
        for scope in reversed(self.s.scopes):
            if n.name in scope:
                return scope[n.name]
        if n.name in self.s.functions:
            raise Unsupported(f"#{n.name} used as a variable (it is a function)")
        return None

    def _Compound(self, n: ast.Compound) -> Any:
        value = self.value(n.nodes[0])
        for node in n.nodes[1:]:
            self.s.active.append(value)
            try:
                value = self.value(node)
            finally:
                self.s.active.pop()
        return value

    def _MethodRef(self, n: ast.MethodRef) -> Any:
        target = self.s.this
        args = self._args(n.args, push_scope_root=True)
        if target is None:
            if n.null_safe:
                return None
            raise spel_error("METHOD_CALL_ON_NULL_OBJECT_NOT_ALLOWED", _method_sig(n.name, args))
        if isinstance(target, JClass):
            found, result = call_static(target.name, n.name, args)
        else:
            found, result = call_method(target, n.name, args)
        if not found:
            raise spel_error("METHOD_NOT_FOUND", _method_sig(n.name, args), _target_class(target))
        return from_json(result)

    def _args(self, nodes: list[ast.Node], push_scope_root: bool) -> list[Any]:
        out = []
        for a in nodes:
            if push_scope_root:
                self.s.active.append(self.s.scope_roots[-1])
            try:
                out.append(self.value(a))
            finally:
                if push_scope_root:
                    self.s.active.pop()
        return out

    def _FuncRef(self, n: ast.FuncRef) -> Any:
        spec = self.s.functions.get(n.name)
        if spec is None:
            raise spel_error("FUNCTION_NOT_DEFINED", n.name)
        args = self._args(n.args, push_scope_root=False)
        params = spec.params
        if spec.varargs:
            if len(args) < len(params) - 1:
                raise spel_error(
                    "INCORRECT_NUMBER_OF_ARGUMENTS_TO_FUNCTION", len(args), len(params)
                )
            fixed = [self._convert_arg(a, t) for a, t in zip(args, params[:-1], strict=False)]
            rest = [self._convert_arg(a, params[-1]) for a in args[len(params) - 1 :]]
            call_args = [*fixed, rest]
        else:
            if len(args) != len(params):
                raise spel_error(
                    "INCORRECT_NUMBER_OF_ARGUMENTS_TO_FUNCTION", len(args), len(params)
                )
            call_args = [self._convert_arg(a, t) for a, t in zip(args, params, strict=True)]
        try:
            result = spec.impl(*call_args)
        except Unsupported:
            raise
        except JavaThrowable as e:
            # InvocationTargetException (message null) wraps what the function threw.
            ite = JavaThrowable("java.lang.reflect.InvocationTargetException", None, e)
            raise spel_error("EXCEPTION_DURING_FUNCTION_CALL", n.name, None, cause=ite) from None
        return from_json(result)

    def _convert_arg(self, value: Any, java_type: str) -> Any:
        if java_type == "Object" or value is None:
            return value
        if java_type == "String":
            return spel_convert(value, "java.lang.String")
        if java_type == "PipelineExecution":
            if isinstance(value, Bean) and value.java_class.endswith("PipelineExecutionImpl"):
                return value
            raise spel_error(
                "TYPE_CONVERSION_ERROR",
                type_descriptor(value),
                PIPELINE_EXECUTION_CLASS,
                cause=converter_not_found(value, PIPELINE_EXECUTION_CLASS),
            )
        raise Unsupported(f"function parameter type {java_type}")

    def _Indexer(self, n: ast.Indexer) -> Any:
        target = self.s.this
        if isinstance(target, Mapping) and isinstance(n.index, ast.PropRef):
            index: Any = n.index.name
        else:
            self.s.active.append(self.s.root)
            try:
                index = self.value(n.index)
            finally:
                self.s.active.pop()
            if index is None:
                raise JavaThrowable("java.lang.IllegalStateException", "No index")
        if target is None:
            raise spel_error("CANNOT_INDEX_INTO_NULL_VALUE")
        if isinstance(target, Mapping):
            return map_get(target, index)
        if isinstance(target, list | tuple | str) and not isinstance(target, JChar):
            idx = (
                index
                if isinstance(index, int) and not isinstance(index, bool)
                else (spel_convert(index, "java.lang.Integer"))
            )
            if idx is None:
                raise JavaThrowable(NPE, None)
            if isinstance(target, JArray):
                if idx >= len(target) or idx < 0:
                    raise spel_error("ARRAY_INDEX_OUT_OF_BOUNDS", len(target), idx)
                return from_json(target[idx])
            if isinstance(target, list | tuple):
                if idx >= len(target):
                    raise spel_error("COLLECTION_INDEX_OUT_OF_BOUNDS", len(target), idx)
                if idx < 0:
                    raise JavaThrowable(
                        INDEX_OOB, f"Index {idx} out of bounds for length {len(target)}"
                    )
                return from_json(target[idx])
            if idx >= len(target):
                raise spel_error("STRING_INDEX_OUT_OF_BOUNDS", len(target), idx)
            if idx < 0:
                raise JavaThrowable(STRING_INDEX_OOB, f"String index out of range: {idx}")
            return str(target)[idx]
        if isinstance(index, str):
            # PropertyIndexingValueRef: an exception from the accessor escapes unwrapped.
            try:
                return from_json(read_property(target, index))
            except JavaThrowable as e:
                raise (e.cause or e) from None
        raise spel_error("INDEXING_NOT_SUPPORTED_FOR_TYPE", type_descriptor(target))

    def _Selection(self, n: ast.Selection) -> Any:
        operand = self.s.this
        if isinstance(operand, Mapping):
            result = JHashMap()
            last_key: Any = None
            for k, v in list(operand.items()):
                val = self._scoped(JEntry(k, from_json(v)), n.expr, None)
                if not isinstance(val, bool):
                    raise spel_error("RESULT_OF_SELECTION_CRITERIA_IS_NOT_BOOLEAN")
                if val:
                    result[k] = v
                    last_key = k
                    if n.variant == "FIRST":
                        return result
            if n.variant in ("FIRST", "LAST") and not result:
                return None
            if n.variant == "LAST":
                return JHashMap({last_key: result[last_key]})
            return result
        if isinstance(operand, list | tuple):
            items: list[Any] = []
            for i, element in enumerate(list(operand)):
                element = from_json(element)
                val = self._scoped(element, n.expr, i)
                if not isinstance(val, bool):
                    raise spel_error("RESULT_OF_SELECTION_CRITERIA_IS_NOT_BOOLEAN")
                if val:
                    if n.variant == "FIRST":
                        return element
                    items.append(element)
            if n.variant in ("FIRST", "LAST") and not items:
                return None
            if n.variant == "LAST":
                return items[-1]
            if isinstance(operand, JArray):
                return JArray(items, operand.component)
            return items
        if operand is None:
            if n.null_safe:
                return None
            raise spel_error("INVALID_TYPE_FOR_SELECTION", "null")
        raise spel_error("INVALID_TYPE_FOR_SELECTION", java_class_name(operand))

    def _Projection(self, n: ast.Projection) -> Any:
        operand = self.s.this
        if isinstance(operand, Mapping):
            return [
                self._scoped(JEntry(k, from_json(v)), n.expr, None)
                for k, v in list(operand.items())
            ]
        if isinstance(operand, list | tuple):
            out = [self._scoped(from_json(e), n.expr, i) for i, e in enumerate(list(operand))]
            if isinstance(operand, JArray):
                return JArray(out, "java.lang.Object")
            return out
        if operand is None:
            if n.null_safe:
                return None
            raise spel_error("PROJECTION_NOT_SUPPORTED_ON_TYPE", "null")
        raise spel_error("PROJECTION_NOT_SUPPORTED_ON_TYPE", java_class_name(operand))

    def _scoped(self, this: Any, expr: ast.Node, index: int | None) -> Any:
        self.s.active.append(this)
        self.s.scope_roots.append(this)
        self.s.scopes.append({"index": index} if index is not None else {})
        try:
            return self.value(expr)
        finally:
            self.s.scopes.pop()
            self.s.scope_roots.pop()
            self.s.active.pop()

    def _InlineList(self, n: ast.InlineList) -> Any:
        values = [self.value(i) for i in n.items]
        return UnmodifiableList(values) if n.constant else values

    def _InlineMap(self, n: ast.InlineMap) -> Any:
        out: dict[Any, Any] = {}
        for k, v in n.pairs:
            key = k.name if isinstance(k, ast.PropRef) else self.value(k)
            out[key] = self.value(v)
        return UnmodifiableMap(out) if n.constant else out

    def _TypeRef(self, n: ast.TypeRef) -> Any:
        if n.dims:
            raise Unsupported("array type references are not emulated")
        return find_type(n.name)

    def _Ctor(self, n: ast.Ctor) -> Any:
        if n.array_dims is not None:
            raise Unsupported("array construction is not emulated")
        args = self._args(n.args, push_scope_root=False)
        try:
            cls = find_type(n.name)
        except JavaThrowable as e:
            raise spel_error(
                "CONSTRUCTOR_INVOCATION_PROBLEM", n.name, _method_sig("", args), cause=e
            ) from None
        return construct(cls.name, args)

    def _BeanRef(self, n: ast.BeanRef) -> Any:
        raise Unsupported("bean references (@name) are not available in Orca's context")

    def _IncDec(self, n: ast.IncDec) -> Any:
        raise Unsupported("++ and -- are not emulated")

    # operators ----------------------------------------------------------------
    def _Unary(self, n: ast.Unary) -> Any:
        if n.op == "!":
            return not _boolean_operand(self.value(n.operand))
        v = self.value(n.operand)
        if is_number(v):
            if n.op == "+":
                return v
            if isinstance(v, float):
                return _make(_num_kind(v), -float(v))
            return _make(_num_kind(v), -int(v))
        raise _operate_error("ADD" if n.op == "+" else "SUBTRACT", v, None)

    def _Ternary(self, n: ast.Ternary) -> Any:
        cond = self.value(n.cond)
        b = cond if isinstance(cond, bool) else spel_convert(cond, "java.lang.Boolean")
        if b is None:
            raise spel_error("TYPE_CONVERSION_ERROR", "null", "boolean")
        return self.value(n.if_true if b else n.if_false)

    def _Elvis(self, n: ast.Elvis) -> Any:
        v = self.value(n.value)
        if v is None or (isinstance(v, str) and v == ""):
            return self.value(n.fallback)
        return v

    def _Assign(self, n: ast.Assign) -> Any:
        value = self.value(n.value)
        if self.s.allow_assignment:
            self._assign(n.target, value)
        return value

    def _assign(self, target: ast.Node, value: Any) -> None:
        if isinstance(target, ast.Compound):
            holder = self.value(target.nodes[0]) if len(target.nodes) > 1 else self.s.this
            for node in target.nodes[1:-1]:
                self.s.active.append(holder)
                try:
                    holder = self.value(node)
                finally:
                    self.s.active.pop()
            self.s.active.append(holder)
            try:
                self._assign(target.nodes[-1], value)
            finally:
                self.s.active.pop()
            return
        obj = self.s.this
        if isinstance(target, ast.PropRef):
            if obj is None:
                raise spel_error("PROPERTY_OR_FIELD_NOT_WRITABLE_ON_NULL", target.name)
            if isinstance(obj, Mapping):
                _map_put(obj, target.name, value)
                return
            raise spel_error("PROPERTY_OR_FIELD_NOT_WRITABLE", target.name, _target_class(obj))
        if isinstance(target, ast.Indexer):
            if isinstance(obj, Mapping) and isinstance(target.index, ast.PropRef):
                key: Any = target.index.name
            else:
                self.s.active.append(self.s.root)
                try:
                    key = self.value(target.index)
                finally:
                    self.s.active.pop()
            if obj is None:
                raise spel_error("CANNOT_INDEX_INTO_NULL_VALUE")
            if isinstance(obj, Mapping):
                _map_put(obj, key, value)
                return
            if isinstance(obj, list) and not isinstance(obj, UnmodifiableList | JArray):
                idx = spel_convert(key, "java.lang.Integer") if not isinstance(key, int) else key
                if idx >= len(obj):
                    raise spel_error("COLLECTION_INDEX_OUT_OF_BOUNDS", len(obj), idx)
                obj[idx] = value
                return
            if isinstance(obj, UnmodifiableList):
                raise JavaThrowable(UOE, None)
            raise Unsupported("assignment into this target is not emulated")
        if isinstance(target, ast.VarRef):
            if target.name in ("this", "root"):
                raise spel_error("NOT_ASSIGNABLE", "#" + target.name)
            self.s.scopes[-1][target.name] = value
            return
        raise spel_error("NOT_ASSIGNABLE", type(target).__name__)

    def _BinOp(self, n: ast.BinOp) -> Any:
        op = n.op
        if op in _CHAIN_OPS:
            return self._chain(n)
        if op == "matches":
            return self._matches(n)
        left = self.value(n.left)
        right = self.value(n.right)
        if op == "^":
            return _power(left, right)
        if op == "==":
            return equality_check(left, right)
        if op == "!=":
            return not equality_check(left, right)
        if op in ("<", "<=", ">", ">="):
            if is_number(left) and is_number(right):
                c = java_compare(left, right)
                if _common_kind(left, right) in ("D", "F") and (
                    float(left) != float(left) or float(right) != float(right)
                ):
                    return False
            else:
                c = java_compare(left, right)
            return {"<": c < 0, "<=": c <= 0, ">": c > 0, ">=": c >= 0}[op]
        if op == "instanceof":
            if not isinstance(right, JClass):
                raise spel_error(
                    "INSTANCEOF_OPERATOR_NEEDS_CLASS_OPERAND",
                    "null" if right is None else java_class_name(right),
                )
            return left is not None and _instance_of(left, right.name)
        if op == "between":
            if not isinstance(right, list | tuple) or len(right) != 2:
                raise spel_error("BETWEEN_RIGHT_OPERAND_MUST_BE_TWO_ELEMENT_LIST")
            low, high = from_json(right[0]), from_json(right[1])
            return java_compare(left, low) >= 0 and java_compare(left, high) <= 0
        raise Unsupported(f"operator {op}")

    def _chain(self, n: ast.BinOp) -> Any:
        """A left-deep chain (``a + b + c``, ``a or b or c``) evaluated left to right without
        recursion, so long concatenations do not exhaust the Python stack."""
        spine: list[ast.BinOp] = []
        node: ast.Node = n
        while isinstance(node, ast.BinOp) and node.op in _CHAIN_OPS:
            spine.append(node)
            node = node.left
        value = self.value(node)
        for b in reversed(spine):
            if b.op == "and":
                value = _boolean_operand(value) and _boolean_operand(self.value(b.right))
            elif b.op == "or":
                value = _boolean_operand(value) or _boolean_operand(self.value(b.right))
            else:
                value = _CHAIN_OPS[b.op](value, self.value(b.right))
        return value

    def _matches(self, n: ast.BinOp) -> bool:
        raw = self.value(n.left)
        left = raw if isinstance(raw, str) else spel_convert(raw, "java.lang.String")
        right = self.value(n.right)
        if left is None:
            raise spel_error("INVALID_FIRST_OPERAND_FOR_MATCHES_OPERATOR", None)
        if not isinstance(right, str):
            raise spel_error("INVALID_SECOND_OPERAND_FOR_MATCHES_OPERATOR", java_to_string(right))
        return java_regex(right).fullmatch(left) is not None


def _map_put(m: Mapping[Any, Any], key: Any, value: Any) -> None:
    if isinstance(m, UnmodifiableMap | EmptyMap) or not isinstance(m, MutableMapping):
        raise JavaThrowable(UOE, None)
    m[key] = value


_CHAIN_OPS: dict[str, Callable[[Any, Any], Any]] = {}  # filled below (and/or handled inline)

_INSTANCE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "java.lang.String": lambda v: isinstance(v, str) and not isinstance(v, JChar),
    "java.lang.Integer": lambda v: is_number(v) and _num_kind(v) == "I",
    "java.lang.Long": lambda v: is_number(v) and _num_kind(v) == "J",
    "java.lang.Double": lambda v: isinstance(v, float) and not isinstance(v, JFloat),
    "java.lang.Boolean": lambda v: isinstance(v, bool),
}


def _instance_of(value: Any, cls: str) -> bool:
    check = _INSTANCE_CHECKS.get(cls)
    if check is not None:
        return check(value)
    return java_class_name(value) == cls


def _string_operand(value: Any) -> str:
    """``OpPlus.convertTypedValueToString``: conversion when possible, else ``String.valueOf``."""
    if isinstance(value, Mapping | Bean | JEntry | JClass):
        return java_to_string(value)
    converted = spel_convert(value, "java.lang.String")
    return java_to_string(converted)


def _plus(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        if k in ("D", "F"):
            return _make(k, float(left) + float(right))
        return _make(k, int(left) + int(right))
    if isinstance(left, str) and isinstance(right, str):
        return str(left) + str(right)
    if isinstance(left, str):
        return str(left) + ("null" if right is None else _string_operand(right))
    if isinstance(right, str):
        return ("null" if left is None else _string_operand(left)) + str(right)
    raise _operate_error("ADD", left, right)


def _minus(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        if k in ("D", "F"):
            return _make(k, float(left) - float(right))
        return _make(k, int(left) - int(right))
    if isinstance(left, str) and is_number(right) and _num_kind(right) == "I" and len(left) == 1:
        return chr((ord(left) - int(right)) & 0xFFFF)
    raise _operate_error("SUBTRACT", left, right)


def _multiply(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        if k in ("D", "F"):
            return _make(k, float(left) * float(right))
        return _make(k, int(left) * int(right))
    if isinstance(left, str) and is_number(right) and _num_kind(right) == "I":
        return str(left) * max(0, int(right))
    raise _operate_error("MULTIPLY", left, right)


def _divide(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        if k in ("D", "F"):
            return _make(k, _float_div(float(left), float(right)))
        return _make(k, _java_idiv(int(left), int(right)))
    raise _operate_error("DIVIDE", left, right)


def _modulus(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        if k in ("D", "F"):
            a, b = float(left), float(right)
            return _make(k, math.nan if b == 0 or math.isinf(a) else math.fmod(a, b))
        return _make(k, _java_irem(int(left), int(right)))
    raise _operate_error("MODULUS", left, right)


def _power(left: Any, right: Any) -> Any:
    if is_number(left) and is_number(right):
        k = _common_kind(left, right)
        try:
            d = math.pow(float(left), float(right))
        except (OverflowError, ValueError):
            d = math.inf if float(left) > 0 or float(right) % 2 == 0 else math.nan
        if k == "D":
            return d
        if k == "F":
            return float(d)  # Math.pow returns double
        if d > INT_MAX or k == "J":
            return JLong(_java_d2i(d, True))
        return _java_d2i(d, False)
    raise _operate_error("POWER", left, right)


_REGEX_CACHE: dict[str, re.Pattern[str]] = {}


def java_regex(pattern: str) -> re.Pattern[str]:
    """Compile a Java regex with Python's engine; constructs Python lacks are unsupported."""
    cached = _REGEX_CACHE.get(pattern)
    if cached is not None:
        return cached
    if re.search(r"\\p\{|\\P\{|\\[QEGZ]|\(\?<[a-zA-Z]|[*+?}]\+", pattern):
        raise Unsupported(f"Java regex construct in {pattern!r} is not emulated")
    try:
        compiled = re.compile(pattern)
    except re.error as e:
        raise spel_error(
            "INVALID_PATTERN", pattern, cause=JavaThrowable(PATTERN_SYNTAX, str(e))
        ) from None
    if len(_REGEX_CACHE) < 512:
        _REGEX_CACHE[pattern] = compiled
    return compiled


def evaluate_ast(
    node: ast.Node,
    root: Any,
    functions: Mapping[str, FunctionSpec],
    allow_assignment: bool = True,
) -> Any:
    return Evaluator(State(root, functions, allow_assignment)).value(node)


_CHAIN_OPS.update(
    {
        "+": _plus,
        "-": _minus,
        "*": _multiply,
        "/": _divide,
        "%": _modulus,
        "and": lambda a, b: None,
        "or": lambda a, b: None,
    }
)
