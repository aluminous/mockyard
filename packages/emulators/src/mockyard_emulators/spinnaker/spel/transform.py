"""Template parsing and Orca's ``ExpressionTransform`` (kork 7.99.1), ported.

``${`` / ``}`` splitting follows Spring's ``TemplateAwareExpressionParser`` (bracket and quote
aware, inner text trimmed); a string with a single ``${...}`` and nothing else keeps the
value's type, anything else is a ``CompositeStringExpression`` whose parts are converted to
``String`` by the conversion service. Failures leave the source untouched and add a summary
entry keyed by the expression without delimiters.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from mockyard_emulators.spinnaker.spel import ast
from mockyard_emulators.spinnaker.spel.errors import (
    PARSE,
    JavaThrowable,
    SpelParseError,
    Unsupported,
)
from mockyard_emulators.spinnaker.spel.evaluator import FunctionSpec, evaluate_ast, spel_convert
from mockyard_emulators.spinnaker.spel.javatypes import JEnum, to_plain
from mockyard_emulators.spinnaker.spel.parser import parse
from mockyard_emulators.spinnaker.spel.render import (
    hashmap_order,
    hashset_to_string,
    java_to_string,
    java_trim,
)

PREFIX, SUFFIX = "${", "}"
UNSUPPORTED_TYPE = "mockyard.spel.Unsupported"

# --------------------------------------------------------------------------- template splitting


@dataclass(frozen=True)
class Part:
    """A literal piece (``node is None``) or one ``${...}`` expression of a template."""

    text: str  # literal text, or the trimmed expression source
    node: ast.Node | None
    is_expression: bool


def _skip_to_suffix(s: str, after_prefix: int) -> int:
    """``TemplateAwareExpressionParser.skipToCorrectEndSuffix``."""
    if s.find(SUFFIX, after_prefix) == -1:
        return -1
    stack: list[tuple[str, int]] = []
    pos, n = after_prefix, len(s)
    pairs = {"}": "{", "]": "[", ")": "("}
    while pos < n:
        if s.startswith(SUFFIX, pos) and not stack:
            break
        ch = s[pos]
        if ch in "{[(":
            stack.append((ch, pos))
        elif ch in "}])":
            if not stack:
                raise SpelParseError(
                    s,
                    pos,
                    f"Found closing '{ch}' at position {pos} without an opening '{pairs[ch]}'",
                    PARSE,
                )
            open_ch, open_pos = stack.pop()
            if open_ch != pairs[ch]:
                raise SpelParseError(
                    s,
                    pos,
                    f"Found closing '{ch}' at position {pos} but most recent opening is "
                    f"'{open_ch}' at position {open_pos}",
                    PARSE,
                )
        elif ch in "'\"":
            end = s.find(ch, pos + 1)
            if end == -1:
                raise SpelParseError(
                    s,
                    pos,
                    f"Found non terminating string literal starting at position {pos}",
                    PARSE,
                )
            pos = end
        pos += 1
    if stack:
        open_ch, open_pos = stack.pop()
        close = {"{": "}", "[": "]", "(": ")"}[open_ch]
        raise SpelParseError(
            s, open_pos, f"Missing closing '{close}' for '{open_ch}' at position {open_pos}", PARSE
        )
    if not s.startswith(SUFFIX, pos):
        return -1
    return pos


def split_template(s: str) -> list[tuple[str, bool, int]]:
    """Split into ``(text, is_expression, offset)``; raises Spring's template ParseExceptions."""
    return list(iter_template(s))


def iter_template(s: str) -> Iterator[tuple[str, bool, int]]:
    start = 0
    while start < len(s):
        prefix_index = s.find(PREFIX, start)
        if prefix_index >= start:
            if prefix_index > start:
                yield (s[start:prefix_index], False, start)
            after = prefix_index + len(PREFIX)
            suffix_index = _skip_to_suffix(s, after)
            if suffix_index == -1:
                raise SpelParseError(
                    s,
                    prefix_index,
                    f"No ending suffix '{SUFFIX}' for expression starting at "
                    f"character {prefix_index}: {s[prefix_index:]}",
                    PARSE,
                )
            if suffix_index == after:
                raise SpelParseError(
                    s,
                    prefix_index,
                    f"No expression defined within delimiter '{PREFIX}{SUFFIX}' "
                    f"at character {prefix_index}",
                    PARSE,
                )
            expr = java_trim(s[after:suffix_index])
            if not expr:
                raise SpelParseError(
                    s,
                    prefix_index,
                    f"No expression defined within delimiter '{PREFIX}{SUFFIX}' "
                    f"at character {prefix_index}",
                    PARSE,
                )
            yield (expr, True, after)
            start = suffix_index + len(SUFFIX)
        else:
            yield (s[start:], False, start)
            start = len(s)


def parse_template(s: str) -> list[Part]:
    """Parse every expression of a template string (first error wins, left to right)."""
    out: list[Part] = []
    for text, is_expr, _ in iter_template(s):
        out.append(Part(text, parse(text) if is_expr else None, is_expr))
    return out


# --------------------------------------------------------------------------- preprocessing


def include_execution_parameter(expression: str, execution_aware: list[str]) -> str:
    """``PipelineExpressionEvaluator.includeExecutionParameter`` (textual rewrite)."""
    for fn in execution_aware:
        if f"#{fn}" in expression and f"#{fn}( #root.execution, " not in expression:
            expression = re.sub(
                "#" + re.escape(fn) + r"\(", f"#{fn}( #root.execution, ", expression
            )
    alias = "deployedServerGroups"
    if alias in expression and f"#{alias}( #root.execution, " not in expression:
        expression = expression.replace(alias, f"#{alias}( #root.execution)")
    return expression


def escape_simple_expression(source: str) -> str:
    """``ExpressionTransform.escapeSimpleExpression`` (Java ``.`` excludes line terminators)."""
    m = re.fullmatch(r"\$\{([^\n\r\u0085  ]*)\}", source)
    if m:
        return java_trim(m.group(1))
    return source.replace("$", "")


# --------------------------------------------------------------------------- results


@dataclass(frozen=True)
class ExpressionError:
    """One failed expression, as Orca records it in ``expressionEvaluationSummary``.

    ``expression`` and ``key`` are both the summary key (expression text without ``${ }``,
    after Orca's helper-function rewrite). ``path`` locates the string in the evaluated tree.
    """

    expression: str
    message: str
    level: str
    key: str | None
    exception_type: str | None = None
    path: tuple[Any, ...] = ()
    timestamp: int = 0
    unsupported: bool = False


@dataclass
class EvalResult:
    """Evaluation output: the new value plus every error, in evaluation order."""

    value: Any
    errors: list[ExpressionError] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, list[dict[str, Any]]]:
        """Errors shaped like Orca's ``expressionEvaluationSummary`` (HashMap key order; one
        entry per distinct description/type/level, as Orca's ``Set<Result>``)."""
        grouped: dict[str, list[dict[str, Any]]] = {}
        seen: set[tuple[str, str, str | None, str]] = set()
        for e in self.errors:
            key = e.key if e.key is not None else e.expression
            ident = (key, e.message, e.exception_type, e.level)
            if ident in seen:
                continue
            seen.add(ident)
            entry: dict[str, Any] = {"description": e.message}
            if e.exception_type is not None:
                entry["exceptionType"] = e.exception_type
            entry["timestamp"] = e.timestamp
            entry["level"] = e.level
            grouped.setdefault(key, []).append(entry)
        return {k: grouped[k] for k in hashmap_order(grouped)}


class EvalContext:
    """Root object, helper functions and switches for one evaluation.

    ``variables`` is the SpEL root (see :func:`build_variables`). ``functions`` adds to or
    replaces Orca's helper functions (values: :class:`FunctionSpec` from
    :func:`build_functions`, or plain callables taking already-evaluated arguments).
    ``allow_assignment=False`` evaluates ``a = b`` to ``b`` without writing. ``clock`` returns
    epoch milliseconds for summary timestamps.
    """

    def __init__(
        self,
        variables: Mapping[str, Any],
        *,
        functions: Mapping[str, Callable[..., Any]] | None = None,
        allow_assignment: bool = True,
        clock: Callable[[], int] | None = None,
    ) -> None:
        from mockyard_emulators.spinnaker.spel.beans import ExecutionView, execution_bean
        from mockyard_emulators.spinnaker.spel.functions import function_specs

        root = variables
        ex = variables.get("execution") if isinstance(variables, Mapping) else None
        if isinstance(ex, Mapping | ExecutionView):
            # A plain execution dict is wrapped in the bean Orca exposes (shallow root copy;
            # nested maps such as ``parameters`` stay shared, so assignments still land there).
            root = {**variables, "execution": execution_bean(ex)}
        self.variables = root
        specs: dict[str, FunctionSpec] = function_specs()
        for name, fn in (functions or {}).items():
            specs[name] = fn if isinstance(fn, FunctionSpec) else _wrap_callable(name, fn)
        self.functions = specs
        self.allow_assignment = allow_assignment
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.execution_aware = hashmap_order(
            n for n, sp in specs.items() if sp.params[:1] == ("PipelineExecution",)
        )


def _wrap_callable(name: str, fn: Callable[..., Any]) -> FunctionSpec:
    import inspect

    try:
        count = len(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        count = 1
    return FunctionSpec(name, tuple("Object" for _ in range(count)), fn)


# --------------------------------------------------------------------------- the transform


def _flatten(o: Any) -> list[Any]:
    if isinstance(o, Mapping):
        out: list[Any] = []
        for x in [*o.keys(), *o.values()]:
            out.extend(_flatten(x))
        return out
    return [o]


class Transformer:
    def __init__(self, ctx: EvalContext, skip: Callable[[tuple, Any], bool] | None) -> None:
        self.ctx = ctx
        self.skip = skip
        self._key_index: dict[int, tuple[Mapping[str, Any], dict[str, list[str]]]] = {}
        self.errors: list[ExpressionError] = []
        self.unsupported: list[str] = []

    # -- tree walk (transformMap / transformList)
    def tree(self, obj: Any, path: tuple[Any, ...] = ()) -> Any:
        if self.skip is not None and self.skip(path, obj):
            return obj
        if isinstance(obj, Mapping):
            return self.map(obj, path)
        if isinstance(obj, list | tuple):
            return self.list(obj, path, None)
        return self.value(obj, {}, path)

    def map(self, src: Mapping[str, Any], path: tuple[Any, ...]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        copy = src
        for key, value in list(src.items()):
            sub = (*path, key)
            new_key = java_to_string(self.value(key, copy, sub)) if isinstance(key, str) else key
            if self.skip is not None and self.skip(sub, value):
                result[new_key] = value
            elif isinstance(value, Mapping):
                result[new_key] = self.map(value, sub)
            elif isinstance(value, list | tuple):
                result[new_key] = self.list(value, sub, copy)
            else:
                result[new_key] = self.value(value, copy, sub)
        return {k: result[k] for k in hashmap_order(result)}

    def list(self, src: Any, path: tuple[Any, ...], context: Mapping[str, Any] | None) -> list[Any]:
        out = []
        for i, item in enumerate(src):
            sub = (*path, i)
            if self.skip is not None and self.skip(sub, item):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(self.map(item, sub))
            elif isinstance(item, list | tuple):
                out.append(self.list(item, sub, context))
            else:
                out.append(self.value(item, context, sub))
        return out

    def _keys(self, source: str, context: Mapping[str, Any] | None) -> list[str]:
        """``getKeys`` with a per-map index (Orca rescans the map for every value)."""
        if not context:
            return []
        cached = self._key_index.get(id(context))
        if cached is None or cached[0] is not context:
            index: dict[str, list[str]] = {}
            for k, v in context.items():
                for x in _flatten(v):
                    if isinstance(x, str):
                        bucket = index.setdefault(x, [])
                        if str(k) not in bucket:
                            bucket.append(str(k))
            cached = (context, index)
            self._key_index[id(context)] = cached
        return cached[1].get(source, [])

    # -- one value (ExpressionTransform.transform)
    def value(self, source: Any, context: Mapping[str, Any] | None, path: tuple[Any, ...]) -> Any:
        if not (isinstance(source, str) and PREFIX in source):
            return source
        preprocessed = include_execution_parameter(source, self.ctx.execution_aware)
        result: Any = None
        escaped: str | None = None
        failure: JavaThrowable | None = None
        unsupported: str | None = None
        unresolved = False
        try:
            parts = parse_template(preprocessed)
            escaped = "".join(p.text for p in parts)
            if len(parts) == 1 and parts[0].is_expression:
                assert parts[0].node is not None
                result = self._eval(parts[0].node)
            else:
                chunks = []
                for p in parts:
                    if not p.is_expression:
                        chunks.append(p.text)
                        continue
                    assert p.node is not None
                    v = self._eval(p.node)
                    text = (
                        v
                        if isinstance(v, str) and type(v) is str
                        else (spel_convert(v, "java.lang.String"))
                    )
                    if text is None:
                        text = PREFIX + p.text + SUFFIX
                        unresolved = True
                    chunks.append(str(text))
                result = "".join(chunks)
        except Unsupported as e:
            unsupported = str(e)
        except JavaThrowable as e:
            failure = e
        except RecursionError:
            unsupported = "expression too deeply nested to evaluate"

        keys = self._keys(source, context)
        fields = hashset_to_string(keys) if keys else preprocessed
        description = f"Failed to evaluate {fields} "
        if escaped is None:
            escaped = escape_simple_expression(source)
        now = self.ctx.clock()
        if unsupported is not None:
            self.unsupported.append(f"{escaped}: {unsupported}")
            self.errors.append(
                ExpressionError(
                    escaped,
                    f"{description}mockyard cannot evaluate this expression: {unsupported}",
                    "ERROR",
                    escaped,
                    UNSUPPORTED_TYPE,
                    path,
                    now,
                    True,
                )
            )
            return source
        if failure is not None:
            original = failure.root()
            msg = failure.message
            if original.message is None or (msg is not None and msg in original.message):
                description += "null" if msg is None else msg
            else:
                description += f"{original.message} - {'null' if msg is None else msg}"
            self.errors.append(
                ExpressionError(
                    escaped,
                    description.replace("$", ""),
                    "ERROR",
                    escaped,
                    original.java_type,
                    path,
                    now,
                )
            )
            return source
        if result is None or unresolved:
            self.errors.append(
                ExpressionError(
                    escaped, f"{description}: {escaped} not found", "INFO", escaped, None, path, now
                )
            )
            if result is None:
                return source
        if isinstance(result, JEnum):  # typesToStringify = ExecutionStatus
            result = result.name
        return to_plain(result, keep_beans=True)

    def _eval(self, node: ast.Node) -> Any:
        return evaluate_ast(node, self.ctx.variables, self.ctx.functions, self.ctx.allow_assignment)


def transform(obj: Any, ctx: EvalContext, skip: Callable[[tuple, Any], bool] | None) -> EvalResult:
    t = Transformer(ctx, skip)
    value = t.tree(obj)
    return EvalResult(value, t.errors, t.unsupported)


def transform_string(text: str, ctx: EvalContext) -> EvalResult:
    t = Transformer(ctx, None)
    value = t.value(text, {}, ())
    return EvalResult(value, t.errors, t.unsupported)
