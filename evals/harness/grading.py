"""Running a case's grade.py and validating what it prints."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cases import Case


class GraderError(RuntimeError):
    pass


@dataclass
class Verdict:
    passed: bool
    assertions: list[dict[str, Any]]
    duration_seconds: float
    error: str | None = None
    raw: str = ""
    failed_ids: list[str] = field(default_factory=list)
    signals: dict[str, Any] = field(default_factory=dict)


def validate_signals(data: dict[str, Any]) -> dict[str, Any]:
    """Optional `signals`: an object of scalars (str, number, bool, null) a grader reports
    beside its assertions, e.g. counts of environment-changing commands. Not pass/fail."""
    signals = data.get("signals", {})
    if not isinstance(signals, dict):
        raise GraderError("`signals` must be an object")
    for key, value in signals.items():
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise GraderError(f"signal {key!r} must be a scalar, got {type(value).__name__}")
    return signals


def validate(data: Any) -> list[dict[str, Any]]:
    """The protocol: {"passed": bool, "assertions": [{id?, text, passed, evidence}],
    "signals"?: {name: scalar}}."""
    if not isinstance(data, dict) or not isinstance(data.get("passed"), bool):
        raise GraderError("grader output must be an object with a boolean `passed`")
    assertions = data.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        raise GraderError("grader output needs a non-empty `assertions` list")
    for a in assertions:
        if (
            not isinstance(a, dict)
            or not isinstance(a.get("text"), str)
            or not isinstance(a.get("passed"), bool)
            or not isinstance(a.get("evidence", ""), str)
        ):
            raise GraderError(
                f"bad assertion {a!r}: needs text (str), passed (bool), evidence (str)"
            )
    if data["passed"] != all(a["passed"] for a in assertions):
        raise GraderError("`passed` must be true exactly when every assertion passed")
    return assertions


def run_grader(
    case: Case,
    workspace: Path,
    transcript: Path | None,
    python: str,
    timeout: float = 180,
    env: dict[str, str] | None = None,
) -> Verdict:
    """`env`: a live case's grader gets the host tools and `MOCKYARD_EVAL_LIVE_INFO`."""
    cmd = [python, str(case.grader), "--workspace", str(workspace)]
    if transcript is not None:
        cmd += ["--transcript", str(transcript)]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=case.path, env=env
        )
    except subprocess.TimeoutExpired:
        return Verdict(
            False, [], time.monotonic() - start, error=f"grader timed out after {timeout}s"
        )
    duration = time.monotonic() - start
    raw = proc.stdout + ("\n[stderr]\n" + proc.stderr if proc.stderr.strip() else "")
    try:
        data = json.loads(proc.stdout)
        assertions = validate(data)
        signals = validate_signals(data)
    except (ValueError, GraderError) as e:
        return Verdict(
            False,
            [],
            duration,
            error=f"grader protocol error: {e}; exit {proc.returncode}",
            raw=raw[-4000:],
        )
    if proc.returncode != 0:
        return Verdict(
            False,
            assertions,
            duration,
            error=f"grader exited {proc.returncode}",
            raw=raw[-4000:],
            signals=signals,
        )
    failed = [a.get("id", a["text"]) for a in assertions if not a["passed"]]
    return Verdict(
        data["passed"], assertions, duration, raw=raw[-4000:], failed_ids=failed, signals=signals
    )
