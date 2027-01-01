"""Running many cases, a few emulators at a time."""

from __future__ import annotations

import fnmatch
import multiprocessing
import re
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import yaml

from .replay import CASES, Case, Check

NO_DEPLOY = {"wait", "manualJudgment", "webhook", "evaluateVariables", "checkPreconditions",
             "pipeline"}
"""Stage types that run without a cluster, Rosco or an artifact download."""


@dataclass
class Result:
    case: str
    checks: list[Check] = field(default_factory=list)
    skipped: str = ""
    error: str = ""
    seconds: float = 0.0

    @property
    def diffs(self) -> list[str]:
        return [f"{c.group}: {c.what}: {d}" for c in self.checks for d in c.diffs] + (
            [self.error] if self.error else [])


def config() -> dict[str, str]:
    """The emulator's ``config/spinnaker/``, as the capture's Spinnaker was configured."""
    return dict(yaml.safe_load(CASES.read_text())["config"])


def why_not(case: Case, target: str) -> str:
    """Why ``case`` cannot run against ``target`` (empty: it can)."""
    if case.extra.get("skip"):
        return str(case.extra["skip"])
    if target == "real" and not (case.types and case.types <= NO_DEPLOY):
        return "deploys or fetches something: the plain containers have no cluster"
    if case.extra.get("git") and not (shutil.which("kustomize") or shutil.which("kubectl")):
        return "needs kustomize (or kubectl kustomize)"
    return ""


def run_one(case: Case, target: Any) -> Result:
    result = Result(case.name, skipped=why_not(case, target.name))
    if not result.skipped:
        started = time.monotonic()
        replay = case.replay(target)
        try:
            replay.run()
        except Exception as exc:  # noqa: BLE001 - reported as this case's failure
            result.error = f"{type(exc).__name__}: {exc}"
        result.checks = replay.checks
        result.seconds = time.monotonic() - started
    return result


def unused_waivers(cases: Iterable[Case], results: list[Result]) -> list[str]:
    """Waivers that no comparison of a full run needed: they would only hide something."""
    waived = {r.case: [(c.what, w) for c in r.checks for w in c.waived] for r in results
              if not r.skipped}
    used: dict[tuple[str, str], bool] = {}
    for case in cases:
        if case.name in waived:
            for w in [*case.all_waivers, *case.extra.get("waivers", ())]:
                key = (w["path"], w.get("in", "*"))
                used[key] = used.get(key, False) or any(
                    fnmatch.fnmatch(what, key[1]) and re.search(key[0], text.split(": ")[0])
                    for what, text in waived[case.name])
    return [f"unused waiver: {path} in {where}" for (path, where), hit in used.items()
            if not hit]


def worker(target: Any, todo: Any, done: Any) -> None:
    try:
        with target:
            for case in iter(todo.get, None):
                done.put(run_one(case, target))
    except Exception as exc:  # noqa: BLE001 - the target did not start
        done.put(Result("", error=f"{type(exc).__name__}: {exc}"))


def run(cases: Iterable[Case], targets: list[Any],
        on_result: Callable[[Result], None] = lambda r: None) -> list[Result]:
    """Every case once, one process per target (comparing is work for the CPU too)."""
    mp = multiprocessing.get_context("spawn")  # as on macOS: the same everywhere
    todo: Any = mp.Queue()
    done: Any = mp.Queue()
    cases = list(cases)
    for case in [*cases, *(None for _ in targets)]:
        todo.put(case)
    processes = [mp.Process(target=worker, args=(t, todo, done)) for t in targets]
    for p in processes:
        p.start()
    results: list[Result] = []
    try:
        while len(results) < len(cases):
            results.append(done.get(timeout=900))  # a real webhook timeout takes 303 s
            on_result(results[-1])
            if not results[-1].case:
                raise RuntimeError(results[-1].error)
    except BaseException:
        todo.cancel_join_thread()  # cases nobody will take: do not wait for that at exit
        for p in processes:
            p.terminate()
        raise
    for p in processes:
        p.join()
    return sorted(results, key=lambda r: r.case)
