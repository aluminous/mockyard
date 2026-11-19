"""The one place that calls the pipeline-expression evaluator (``mockyard.spinnaker.spel``).

Everything else in the emulator goes through :class:`Expressions`, so the evaluator's
interface is used in exactly one module. Values without ``${`` are returned unchanged
without calling the evaluator at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from mockyard.spinnaker import spel
from mockyard.spinnaker.model import jmap
from mockyard.spinnaker.spel.render import java_to_string

T = TypeVar("T")


class ExpressionsUnavailable(RuntimeError):
    """The evaluator is not implemented (yet) for something the emulator needs."""


@dataclass
class Evaluated:
    value: Any
    summary: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    """Template variables a plan failed on (``Missing template variable values``)."""

    @property
    def errors(self) -> list[str]:
        """Every summary description, in summary order (``exception.details.errors``)."""
        return [str(e.get("description", "")) for entries in self.summary.values()
                for e in entries]


def has_expression(value: Any) -> bool:
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, Mapping):
        return any(has_expression(k) or has_expression(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(has_expression(v) for v in value)
    return False


_URL_CALL = re.compile(r"fromurl\s*\(", re.IGNORECASE)


def reaches_url(value: Any) -> bool:
    """Whether evaluating ``value`` can call a ``#fromUrl``-family function (a cheap check of
    the source text: ``fromUrl(``, ``jsonFromUrl(``, ...)."""
    if isinstance(value, str):
        return "${" in value and _URL_CALL.search(value) is not None
    if isinstance(value, Mapping):
        return any(reaches_url(k) or reaches_url(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(reaches_url(v) for v in value)
    return False


async def off_loop(source: Any, fn: Callable[..., T], *args: Any, timing: Any = None,
                   **kw: Any) -> T:
    """``fn(*args, **kw)``, in a worker thread when ``source`` can reach a URL function: the
    fetch is synchronous, and a URL served by the same process (``mockyard serve all``: the
    GHES emulator, a mock) needs the event loop free to answer. Everything else is evaluated
    inline, as before. ``timing`` marks the call as real I/O (emulated time stands still)."""
    if not reaches_url(source):
        return fn(*args, **kw)
    with timing.io() if timing is not None else contextlib.nullcontext():
        return await asyncio.to_thread(fn, *args, **kw)


def _summary(result: spel.EvalResult) -> dict[str, list[dict[str, Any]]]:
    try:
        raw = result.summary()
    except NotImplementedError as exc:
        raise ExpressionsUnavailable("spel.EvalResult.summary is not implemented") from exc
    out: dict[str, list[dict[str, Any]]] = {}
    stamp = int(time.time() * 1000)
    for key, entries in (raw or {}).items():
        fixed = []
        for entry in entries:
            item = dict(entry)
            item.setdefault("timestamp", stamp)
            fixed.append(item)
        out[str(key)] = fixed
    return jmap(out, deep=False)


_WRAPPED = re.compile(r"\$\{(.*)\}")


def precondition_source(expression: Any) -> str:
    """``ExpressionPreconditionTask``: ``'${' + stageData.expression + '}'`` where
    ``StageData.expression`` is a String defaulting to ``"false"`` (Jackson turns a stored
    boolean ``true`` into ``"true"``)."""
    return "${" + java_to_string(expression) + "}"


def precondition_result(value: Any) -> str:
    """The task's ``String expression = result.expression`` (Groovy cast: ``toString``),
    then the full match of ``${(.*)}`` (Groovy ``=~`` and ``matches()``) strips the
    delimiters a failed evaluation left in place."""
    text = value if isinstance(value, str) else java_to_string(value)
    m = _WRAPPED.fullmatch(text)
    return m.group(1) if m else text


def _call(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    try:
        return fn(*args, **kw)
    except NotImplementedError as exc:
        raise ExpressionsUnavailable(
            f"the expression evaluator does not implement {fn.__name__} yet") from exc


def http_fetcher(url: str) -> str:
    """``#fromUrl`` and friends: a plain GET (the corpus recorded
    ``User-Agent: Apache-HttpClient/4.5.13 (Java/11.0.5)``); errors propagate to the
    evaluator, which records them like Orca."""
    import httpx

    resp = httpx.get(url, headers={"User-Agent": "Apache-HttpClient/4.5.13 (Java/11.0.5)",
                                   "Accept-Encoding": "gzip,deflate"}, timeout=10.0,
                     trust_env=False)
    resp.raise_for_status()
    return resp.text


class Expressions:
    """Thin adapter over :mod:`mockyard.spinnaker.spel`.

    ``fetcher`` backs ``#fromUrl``/``#jsonFromUrl``/...; ``pipeline_lookup(app, name)``
    backs ``#pipelineId``."""

    def __init__(self, *, fetcher: Callable[[str], str] | None = http_fetcher,
                 pipeline_lookup: Callable[[str, str], str | None] | None = None) -> None:
        self.fetcher = fetcher
        self.pipeline_lookup = pipeline_lookup

    def _functions(self, execution: Mapping[str, Any] | None,
                   stage: Mapping[str, Any] | None) -> Any:
        return _call(spel.build_functions, execution, stage, fetcher=self.fetcher,
                     pipeline_lookup=self.pipeline_lookup)

    @staticmethod
    def stage_variables(execution: Mapping[str, Any], stage: Mapping[str, Any], *,
                        parameters: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        """Orca's SpEL root for ``stage`` (context keys, ``execution``, ``trigger``,
        ``parameters``, ``scmInfo``, ancestors' outputs as fallback)."""
        return _call(spel.build_variables, execution, stage, parameters=parameters)

    @staticmethod
    def execution_variables(execution: Mapping[str, Any]) -> Mapping[str, Any]:
        """Gate's ``evaluateExpression`` root: the execution without a stage."""
        return _call(spel.build_variables, execution, None)

    @staticmethod
    def creation_variables(trigger: Mapping[str, Any], parameters: Mapping[str, Any]
                           ) -> dict[str, Any]:
        """The root of the creation-time pass: the trigger, no execution yet."""
        return {"trigger": trigger, "parameters": parameters, "execution": None,
                "scmInfo": None}

    @staticmethod
    def available() -> bool:
        try:
            spel.evaluate_string("${1}", spel.EvalContext({}))
        except NotImplementedError:
            return False
        except Exception:  # noqa: BLE001 - implemented but unhappy: still "available"
            return True
        return True

    def evaluate(self, obj: Any, variables: Mapping[str, Any], *,
                 execution: Mapping[str, Any] | None = None,
                 stage: Mapping[str, Any] | None = None,
                 skip: Callable[[tuple, Any], bool] | None = None,
                 allow_assignment: bool = True) -> Evaluated:
        """Evaluate every ``${...}`` in ``obj`` against ``variables`` (Orca's leave-on-failure
        semantics are the evaluator's job). ``execution``/``stage`` bind ``#stage`` etc."""
        if not has_expression(obj):
            return Evaluated(obj)
        functions = self._functions(execution, stage)
        ctx = spel.EvalContext(variables, functions=functions,
                               allow_assignment=allow_assignment)
        result = _call(spel.evaluate_tree, obj, ctx, skip=skip)
        return Evaluated(_call(spel.to_json_value, result.value), _summary(result))

    def evaluate_precondition(self, expression: Any, variables: Mapping[str, Any], *,
                              execution: Mapping[str, Any] | None = None,
                              stage: Mapping[str, Any] | None = None) -> Evaluated:
        """``ExpressionPreconditionTask``: ``{"expression": "${<expression>}"}`` processed
        like a context (so error texts read ``Failed to evaluate [expression] ...``).
        ``value`` is the stored ``expressionResult`` string; the precondition passes when it
        equals ``true`` ignoring case (``Boolean.valueOf``)."""
        functions = self._functions(execution, stage)
        ctx = spel.EvalContext(variables, functions=functions)
        result = _call(spel.evaluate_tree, {"expression": precondition_source(expression)},
                       ctx)
        return Evaluated(precondition_result(result.value["expression"]), _summary(result))

    def evaluate_string(self, text: str, variables: Mapping[str, Any], *,
                        execution: Mapping[str, Any] | None = None,
                        stage: Mapping[str, Any] | None = None) -> Evaluated:
        if "${" not in text:
            return Evaluated(text)
        ctx = spel.EvalContext(variables, functions=self._functions(execution, stage))
        result = _call(spel.evaluate_string, text, ctx)
        return Evaluated(_call(spel.to_json_value, result.value), _summary(result))

    def plan(self, obj: Any, template_variables: Mapping[str, Any]) -> Evaluated:
        """v2 planning: substitute ``templateVariables`` only."""
        if not has_expression(obj):
            return Evaluated(obj)
        result = _call(spel.plan_template_variables, obj, template_variables)
        out = Evaluated(_call(spel.to_json_value, result.value), _summary(result))
        out.missing = list(_call(spel.missing_template_variables, result))
        return out

    @staticmethod
    def find(obj: Any) -> list[str]:
        if not has_expression(obj):
            return []
        return list(_call(spel.find_expressions, obj))

    def unsupported(self, expression: str) -> list[str]:
        return list(_call(spel.check_supported, expression,
                          url_functions=self.fetcher is not None,
                          pipeline_lookup=self.pipeline_lookup is not None))
