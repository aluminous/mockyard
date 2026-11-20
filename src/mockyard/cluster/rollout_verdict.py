"""The analysis-verdict mock: a project mock tests flip to make an AnalysisRun pass, fail, be
inconclusive or hang, without Prometheus (docs/testing.md, "Analysis verdicts")."""

from __future__ import annotations

import re
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import Any

from mockyard.core.errors import MockyardError
from mockyard.core.naming import check_dns_label

DEFAULT_NAME = "analysis-verdict"
VERDICTS = ("pass", "fail", "inconclusive", "hang")
FILES = ("mock.py", "mock.yaml", "test_mock.py", "analysistemplate.yaml")


def asset(name: str) -> str:
    return (resources.files("mockyard.cluster") / "rollout_assets" / DEFAULT_NAME / name
            ).read_text()


def write_verdict_mock(mocks_dir: Path, name: str = DEFAULT_NAME, *,
                       force: bool = False) -> Path:
    """Write the mock (`mock.py`, `mock.yaml`) and the example AnalysisTemplates
    (`analysistemplate.yaml`) into `<mocks_dir>/<name>/`; returns that folder."""
    try:
        check_dns_label(name, "mock name")
    except ValueError as e:
        raise MockyardError(str(e)) from None
    dest = Path(mocks_dir) / name
    if dest.exists() and any(dest.iterdir()) and not force:
        raise MockyardError(f"{dest} exists and is not empty", hint="pass --force to overwrite")
    dest.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        text = asset(f)
        if name != DEFAULT_NAME:
            text = text.replace(DEFAULT_NAME, name)
        (dest / f).write_text(text)
    return dest


# -- the values a verdict answers under the user's own conditions ------------------------------
_OPS: dict[str, Callable[[float, float], bool]] = {
    "<=": lambda v, t: v <= t, ">=": lambda v, t: v >= t, "==": lambda v, t: v == t,
    "!=": lambda v, t: v != t, "<": lambda v, t: v < t, ">": lambda v, t: v > t}
_OPERAND = r"(?:asFloat\(\s*)?result(?:\[0\])?\s*\)?"
_CMP = re.compile(rf"^\(?\s*{_OPERAND}\s*(<=|>=|==|!=|<|>)\s*(-?[0-9.]+(?:[eE][-+]?\d+)?)\s*\)?$")
_GUARD = re.compile(r"^\(?\s*len\(\s*result\s*\)\s*(>\s*0|>=\s*1|==\s*1)\s*\)?$")


def parse_condition(text: str) -> list[tuple[str, float]]:
    """`result[0] < 0.02`, `asFloat(result) >= 0.95`, `len(result) > 0 && result[0] <= 500`
    (comparisons of the first result with numbers, joined by `&&`) as (operator, number)
    pairs; ValueError for anything else."""
    out: list[tuple[str, float]] = []
    for part in str(text).split("&&"):
        part = part.strip()
        if _GUARD.match(part):
            continue
        m = _CMP.match(part)
        if not m:
            raise ValueError(f"cannot read the condition {text!r}: Mockyard reads comparisons "
                             "of result / result[0] with a number joined by &&; give the "
                             "values instead (values={'pass': ..., 'fail': ...})")
        out.append((m.group(1), float(m.group(2))))
    return out


def values_for(success: str | None, failure: str | None) -> dict[str, float]:
    """A value per verdict under these conditions, decided as Argo does
    (utils/evaluate/evaluate.go `EvaluateResult`): no failureCondition means a value that
    misses the successCondition fails, no successCondition means a value that misses the
    failureCondition passes, and Inconclusive needs both (neither met). `inconclusive` is
    left out when the conditions allow none."""
    ok = parse_condition(success) if success else None
    bad = parse_condition(failure) if failure else None
    if ok is None and bad is None:
        raise ValueError("the metric has neither successCondition nor failureCondition: "
                         "every measurement passes")

    def meets(cond: list[tuple[str, float]], v: float) -> bool:
        return all(_OPS[op](v, t) for op, t in cond)

    def phase(v: float) -> str:
        s = meets(ok, v) if ok is not None else None
        f = meets(bad, v) if bad is not None else None
        if f is None:
            f = not s
        if s is None:
            s = not f
        return "fail" if f else ("pass" if s else "inconclusive")

    ts = sorted({t for c in (ok or [], bad or []) for _, t in c})
    cands = [0.0, 1.0, *((a + b) / 2 for a, b in zip(ts, ts[1:], strict=False))]
    for t in ts:
        cands += [t / 2, 2 * t, (t + 1) / 2, t, t + 1, t - 1, 10 * t + 1]
    out: dict[str, float] = {}
    for v in cands:
        out.setdefault(phase(v), round(v, 6))
    missing = {"pass", "fail"} - set(out)
    if missing:
        raise ValueError(f"no value found for {', '.join(sorted(missing))} under "
                         f"success={success!r} failure={failure!r}; give the values instead")
    return out


def template_values(source: Any, metric: str | None = None) -> dict[str, float]:
    """`values_for` the conditions of an AnalysisTemplate (a dict, YAML text or a file; the
    first AnalysisTemplate or ClusterAnalysisTemplate in it) or of one metric (a dict with
    `successCondition`/`failureCondition`). `metric` picks the metric by name (default: the
    only one)."""
    import yaml

    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source
                                    and Path(source).is_file()):
        source = Path(source).read_text()
    docs = [d for d in yaml.safe_load_all(source) if d] if isinstance(source, str) \
        else [source]
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if "successCondition" in doc or "failureCondition" in doc:
            return values_for(doc.get("successCondition"), doc.get("failureCondition"))
        metrics = (doc.get("spec") or {}).get("metrics") or []
        if not metrics:
            continue
        if metric is not None:
            metrics = [m for m in metrics if m.get("name") == metric]
            if not metrics:
                continue
        if len(metrics) > 1:
            raise ValueError(f"the template has metrics {[m.get('name') for m in metrics]}: "
                             "pass metric=")
        return values_for(metrics[0].get("successCondition"),
                          metrics[0].get("failureCondition"))
    raise ValueError("no AnalysisTemplate metric found" +
                     (f" named {metric!r}" if metric else ""))
