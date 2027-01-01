from __future__ import annotations

from typing import Any

import pytest

from mockyard_emulators.spinnaker.spel import EvalContext, EvalResult, evaluate_string


def make_ctx(**variables: Any) -> EvalContext:
    base: dict[str, Any] = {
        "parameters": {
            "x": "42",
            "name": "Golden App",
            "csv": "a,b,c",
            "flag": "true",
            "empty": "",
            "ratio": "2.5",
        },
        "trigger": {"type": "manual", "user": "u", "payload": {"k": "v", "n": 3}},
    }
    base.update(variables)
    return EvalContext(base, clock=lambda: 7)


@pytest.fixture
def ev():
    """``ev(text, **vars) -> EvalResult`` with a fixed root and clock."""

    def run(text: str, ctx: EvalContext | None = None, **variables: Any) -> EvalResult:
        return evaluate_string(text, ctx or make_ctx(**variables))

    return run


@pytest.fixture
def val(ev):
    """Value of a successful evaluation (asserts there was no error)."""

    def run(text: str, **variables: Any) -> Any:
        r = ev(text, **variables)
        assert not r.errors, r.errors
        return r.value

    return run


@pytest.fixture
def err(ev):
    """The single error of a failing evaluation (asserts the text was left unchanged)."""

    def run(text: str, **variables: Any):
        r = ev(text, **variables)
        assert len(r.errors) == 1, r.errors
        assert r.value == text
        return r.errors[0]

    return run
