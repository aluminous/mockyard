"""Static checks: finding expressions in a tree and deciding whether the emulator can run them.

``check_supported`` separates "the emulator cannot reproduce this" (a reason string, used to
refuse a template at load time) from "real Orca fails this at runtime" (no reason: the
evaluator reproduces the recorded failure). Syntax errors belong to the second group.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from mockyard_emulators.spinnaker.spel import ast
from mockyard_emulators.spinnaker.spel.errors import JavaThrowable, Unsupported
from mockyard_emulators.spinnaker.spel.evaluator import (
    ALLOWED_TYPES,
    KNOWN_JDK_TYPES,
    java_regex,
    resolve_type_name,
)
from mockyard_emulators.spinnaker.spel.functions import (
    EXECUTION_AWARE,
    KNOWN_FUNCTIONS,
    URL_FUNCTIONS,
)
from mockyard_emulators.spinnaker.spel.methods import (
    BOOLEAN_METHODS,
    ENUM_METHODS,
    LIST_METHODS,
    MAP_METHODS,
    NUMBER_METHODS,
    STRING_METHODS,
)
from mockyard_emulators.spinnaker.spel.parser import parse
from mockyard_emulators.spinnaker.spel.transform import (
    PREFIX,
    _skip_to_suffix,
    include_execution_parameter,
    split_template,
)

#: Methods implemented on some receiver type (plus bean getters ``getX``/``isX``).
IMPLEMENTED_METHODS = (
    set(STRING_METHODS)
    | set(LIST_METHODS)
    | set(MAP_METHODS)
    | set(NUMBER_METHODS)
    | set(BOOLEAN_METHODS)
    | set(ENUM_METHODS)
)
#: Methods real Orca resolves as "not found" because kork filters their return type.
FILTERED_METHODS = {"get", "getOrDefault", "getClass", "getKey", "getValue"}

#: Static members of allowed types that the emulator implements.
IMPLEMENTED_STATICS: dict[str, set[str]] = {
    "java.lang.Math": {
        "max",
        "min",
        "abs",
        "floor",
        "ceil",
        "sqrt",
        "log",
        "log10",
        "exp",
        "signum",
        "rint",
        "round",
        "pow",
    },
    "java.lang.String": {"valueOf", "join"},
    "java.lang.Integer": {"valueOf", "parseInt", "toString"},
    "java.lang.Long": {"valueOf", "parseLong", "toString"},
    "java.lang.Double": {"valueOf", "parseDouble"},
    "java.lang.Boolean": {"valueOf", "parseBoolean"},
    "java.net.URLEncoder": {"encode"},
}
IMPLEMENTED_CONSTRUCTORS = {
    "java.lang.String",
    "java.lang.Integer",
    "java.lang.Long",
    "java.lang.Double",
    "java.lang.Boolean",
}


def _strings(obj: Any) -> Iterable[str]:
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, str):
            yield o
        elif isinstance(o, Mapping):
            items = list(o.items())
            for k, v in reversed(items):
                stack.append(v)
                stack.append(k)
        elif isinstance(o, list | tuple):
            stack.extend(reversed(o))


def find_expressions(obj: Any) -> list[str]:
    """Every ``${...}`` found in strings (keys included) of ``obj``, in document order.

    Each item is the ``${...}`` text as written, delimited the way Spring's template parser
    delimits it (brackets and quotes balanced); an unterminated or malformed one is returned
    from its ``${`` to the end of the string.
    """
    out: list[str] = []
    for s in _strings(obj):
        pos = 0
        while True:
            start = s.find(PREFIX, pos)
            if start < 0:
                break
            try:
                close = _skip_to_suffix(s, start + len(PREFIX))
            except JavaThrowable:
                close = -1
            if close < 0:
                out.append(s[start:])
                break
            out.append(s[start : close + 1])
            pos = close + 1
    return out


def check_supported(
    expression: str,
    *,
    url_functions: bool = False,
    pipeline_lookup: bool = False,
    extra_functions: Iterable[str] = (),
) -> list[str]:
    """Reasons ``expression`` is outside what the emulator reproduces; ``[]`` = supported.

    ``expression`` is either a template string containing ``${...}`` (every part is checked)
    or a bare expression body. Expressions real Orca rejects (syntax errors, forbidden types,
    unknown properties) are *supported*: the emulator reproduces the failure.
    ``url_functions`` / ``pipeline_lookup`` say whether the caller configured a URL fetcher /
    a Front50 pipeline lookup; ``extra_functions`` are names the caller registers itself.
    """
    reasons: list[str] = []
    known = set(KNOWN_FUNCTIONS) | set(extra_functions)
    bodies: list[str]
    if PREFIX in expression:
        pre = include_execution_parameter(expression, list(EXECUTION_AWARE))
        try:
            bodies = [t for t, is_expr, _ in split_template(pre) if is_expr]
        except JavaThrowable:
            return []
    else:
        bodies = [include_execution_parameter(expression, list(EXECUTION_AWARE))]
    for body in bodies:
        try:
            node = parse(body)
        except Unsupported as e:
            reasons.append(str(e))
            continue
        except JavaThrowable:
            continue  # Orca fails the same way at runtime
        except RecursionError:
            reasons.append("expression too deeply nested")
            continue
        reasons.extend(_check_node(node, known, url_functions, pipeline_lookup))
    return list(dict.fromkeys(reasons))


def _check_node(node: ast.Node, known: set[str], url: bool, lookup: bool) -> list[str]:
    reasons: list[str] = []
    static_calls = {
        id(b)
        for c in ast.walk(node)
        if isinstance(c, ast.Compound)
        for a, b in zip(c.nodes, c.nodes[1:], strict=False)
        if isinstance(a, ast.TypeRef)
    }
    for n in ast.walk(node):
        if isinstance(n, ast.BeanRef):
            reasons.append(f"bean reference @{n.name}")
        elif isinstance(n, ast.IncDec):
            reasons.append("increment/decrement operator")
        elif isinstance(n, ast.FuncRef):
            if n.name not in known:
                reasons.append(f"unknown helper function #{n.name}")
            elif n.name in URL_FUNCTIONS and not url:
                reasons.append(f"#{n.name} needs a URL fetcher")
            elif n.name.startswith("pipelineId") and not lookup:
                reasons.append(f"#{n.name} needs a Front50 pipeline lookup")
        elif isinstance(n, ast.VarRef):
            if n.name in known:
                reasons.append(f"#{n.name} used as a variable")
        elif isinstance(n, ast.TypeRef):
            reasons.extend(_type_reasons(n.name, n.dims))
        elif isinstance(n, ast.Ctor):
            if n.array_dims is not None:
                reasons.append("array construction")
            full = resolve_type_name(n.name)
            if full in ALLOWED_TYPES and full not in IMPLEMENTED_CONSTRUCTORS:
                reasons.append(f"constructor of {full}")
            elif full not in ALLOWED_TYPES:
                reasons.extend(_type_reasons(n.name, 0))
        elif isinstance(n, ast.MethodRef):
            if id(n) not in static_calls:
                reasons.extend(_method_reasons(n))
        elif isinstance(n, ast.BinOp) and n.op == "matches" and isinstance(n.right, ast.Lit):
            if isinstance(n.right.value, str):
                try:
                    java_regex(n.right.value)
                except Unsupported as e:
                    reasons.append(str(e))
                except JavaThrowable:
                    pass
    reasons.extend(_static_call_reasons(node))
    return reasons


def _type_reasons(name: str, dims: int) -> list[str]:
    if dims:
        return [f"array type T({name}[])"]
    full = resolve_type_name(name)
    if full in ALLOWED_TYPES or full in KNOWN_JDK_TYPES or name in KNOWN_JDK_TYPES:
        return []
    return [f"type {name} (emulator cannot tell whether Orca's JVM has it)"]


def _method_reasons(n: ast.MethodRef) -> list[str]:
    name = n.name
    if name in IMPLEMENTED_METHODS or name in FILTERED_METHODS:
        return []
    if (name.startswith("get") or name.startswith("is")) and not n.args:
        return []  # bean getter; unknown getters fail like Orca
    return [f"method {name}() is not in the emulator's allow-list"]


def _static_call_reasons(node: ast.Node) -> list[str]:
    reasons = []
    for n in ast.walk(node):
        if not isinstance(n, ast.Compound):
            continue
        for a, b in zip(n.nodes, n.nodes[1:], strict=False):
            if isinstance(a, ast.TypeRef):
                full = resolve_type_name(a.name)
                if full not in ALLOWED_TYPES:
                    continue
                if isinstance(b, ast.MethodRef):
                    if b.name not in IMPLEMENTED_STATICS.get(full, set()):
                        reasons.append(f"static {full}.{b.name}()")
                elif isinstance(b, ast.PropRef):
                    pass  # static field reads fail in Orca (getter lookup); reproduced
    return reasons
