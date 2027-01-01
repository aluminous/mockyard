"""Pipeline-expression (SpEL subset) evaluator for the Spinnaker emulator.

Reproduces how Orca 2.19 (Spinnaker 1.25.4) evaluates ``${...}`` in pipeline JSON: Spring
5.2.9 SpEL with kork's allow-lists, Orca's helper functions and ``ExpressionTransform``'s
leave-on-failure rules. See ``docs/spinnaker-expressions.md`` for the supported grammar, the
rendering and failure rules, and what is refused.

Typical use by the executor::

    variables = build_variables(execution, stage)            # Orca's SpEL root for the stage
    ctx = EvalContext(variables, functions=build_functions(execution, stage))
    result = evaluate_tree(stage["context"], ctx)
    stage["context"] = result.value
    if result.errors:
        stage["context"]["expressionEvaluationSummary"] = result.summary()
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from mockyard_emulators.spinnaker.spel.beans import build_variables, plan_variables
from mockyard_emulators.spinnaker.spel.functions import Fetcher, PipelineLookup, function_specs
from mockyard_emulators.spinnaker.spel.javatypes import to_plain
from mockyard_emulators.spinnaker.spel.support import check_supported, find_expressions
from mockyard_emulators.spinnaker.spel.transform import (
    EvalContext,
    EvalResult,
    ExpressionError,
    transform,
    transform_string,
)

__all__ = [
    "EvalContext",
    "EvalResult",
    "ExpressionError",
    "build_functions",
    "build_variables",
    "check_supported",
    "evaluate_string",
    "evaluate_tree",
    "find_expressions",
    "missing_template_variables",
    "plan_template_variables",
    "plan_variables",
    "to_json_value",
]


def to_json_value(value: Any) -> Any:
    """JSON-compatible copy of an evaluation result, as Jackson would store it.

    ``EvalResult.value`` keeps Java objects an expression returned (``${#currentStage()}``,
    ``${#stage('x')}``, ``${execution}``) as beans, the way Orca keeps them in the live stage
    context so later passes do not re-evaluate inside them. Call this before persisting.
    """
    return to_plain(value)


def evaluate_string(text: str, ctx: EvalContext) -> EvalResult:
    """Evaluate every ``${...}`` in ``text`` (Orca ``transformString``: no enclosing map, so
    error texts read ``Failed to evaluate <text> ...``)."""
    return transform_string(text, ctx)


def evaluate_tree(
    obj: Any, ctx: EvalContext, *, skip: Callable[[tuple, Any], bool] | None = None
) -> EvalResult:
    """Walk dicts/lists like Orca's ``transformMap``/``transformList`` and return a new tree.

    Map keys are evaluated too (Orca does). Output maps are in ``java.util.HashMap``
    iteration order, as Orca stores them. ``skip(path, value)`` returning true copies that
    subtree unevaluated (``path`` is the tuple of keys/indexes from the root).
    """
    return transform(obj, ctx, skip)


def build_functions(
    execution: Mapping[str, Any] | None,
    current_stage: Mapping[str, Any] | None,
    *,
    fetcher: Fetcher | None = None,
    pipeline_lookup: PipelineLookup | None = None,
) -> dict[str, Callable[..., Any]]:
    """Orca's helper functions for evaluating ``current_stage`` of ``execution``.

    Execution-aware functions (``#stage``, ``#judgment``, ...) receive ``#root.execution``
    as Orca rewrites them, so ``execution`` itself is only needed through the root
    (:func:`build_variables`); ``current_stage`` backs ``#currentStage()``. URL functions
    need ``fetcher`` and ``#pipelineId*`` need ``pipeline_lookup``; without them those
    functions report the expression as unsupported.
    """
    del execution  # reached through #root.execution, exactly like Orca
    return dict(function_specs(current_stage, fetcher=fetcher, pipeline_lookup=pipeline_lookup))


def plan_template_variables(obj: Any, template_variables: Mapping[str, Any]) -> EvalResult:
    """v2 template planning (``V2Util.planPipeline``): evaluate against a root holding only
    ``templateVariables`` (plus Orca's empty ``parameters``, null ``trigger``/``scmInfo``).

    Runtime expressions fail there and stay as text, with INFO/ERROR summary entries exactly
    like the recorded plan responses. Use :func:`missing_template_variables` on the result for
    Orca's "Missing template variable values" check.
    """
    ctx = EvalContext(plan_variables(template_variables), functions=build_functions(None, None))
    return transform(obj, ctx, None)


def missing_template_variables(result: EvalResult) -> list[str]:
    """Template variables a plan failed on (summary keys ``templateVariables.<name>``)."""
    return [
        k[len("templateVariables.") :]
        for k in result.summary()
        if k.startswith("templateVariables.")
    ]
