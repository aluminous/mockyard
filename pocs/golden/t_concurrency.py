"""Session 3, item 1: limitConcurrent / keepWaitingPipelines queueing.

Each case uses its own application (small execution lists) and a pipeline whose first stage is a
manual judgment "Hold", so the capture decides when each execution ends. Writes
fixtures/spinnaker/1.25.4/features/limit-concurrent/<case>/.
Run: uv run python pocs/golden/t_concurrency.py [case ...]
"""

from __future__ import annotations

import sys
import time

from cases import run_all, stage, wait
from common import ensure_template
from features import ABSENT, F, Case, ensure_app, pipeline, save
from lib import session

D = f"{F}/limit-concurrent"


def hold_stages() -> list[dict]:
    return [stage("1", "manualJudgment", "Hold", instructions="golden capture hold", judgmentInputs=[],
                  failPipeline=True),
            wait("2", "After", 1, ["1"])]


def hold(app: str, name: str, **extra) -> dict:
    return pipeline(app, name, hold_stages(), **extra)


def run(folder: str, app: str, bodies: list[dict], script, template: dict | None = None) -> None:
    with session(f"{D}/{folder}") as cap:
        ensure_app(cap, app)
        if template is not None:
            cap.save("template.json", template)
            ensure_template(cap, template)
        cfgs = []
        for i, body in enumerate(bodies):
            cap.save(f"pipeline{'' if i == 0 else i + 1}.json", body)
            cfgs.append(save(cap, body, record=f"save-pipeline{'' if i == 0 else i + 1}"))
        for i, body in enumerate(bodies):
            cap.call(f"stored-config{'' if i == 0 else i + 1}", "GET",
                     f"/applications/{app}/pipelineConfigs/{body['name']}", note="config as stored by Front50")
        c = Case(cap, app)
        try:
            script(c, [cfg["id"] for cfg in cfgs], [b["name"] for b in bodies])
            c.drain()
        finally:
            c.done()


def basic(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(8)
    c.look("b-waiting", ids)
    c.answer("a")
    c.wait_stage("b", timeout=180)
    c.look("b-started", ids)


def after_terminal(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(8)
    c.look("b-waiting", ids)
    c.answer("a", "stop")
    c.wait_stage("b", timeout=180)
    c.look("after-a-terminal", ids)


def after_cancel(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(8)
    c.look("b-waiting", ids)
    c.cancel("a", "golden capture: cancel the running execution")
    c.wait_stage("b", timeout=180)
    c.look("after-a-canceled", ids)


def three(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(8)
    c.look("b-waiting", ids)
    c.trigger("c", names[0])
    time.sleep(8)
    c.look("c-triggered", ids)
    c.answer("a")
    c.w.wait(lambda: c.stage_is("b", "Hold") or c.stage_is("c", "Hold"), 180, "b or c started")
    time.sleep(5)
    c.look("after-a", ids)
    first = "b" if c.stage_is("b", "Hold") else "c"
    c.answer(first)
    second = "c" if first == "b" else "b"
    c.w.wait(lambda: c.stage_is(second, "Hold") or c.w.status(second) in {"CANCELED", "SUCCEEDED", "TERMINAL"},
             120, "second started or final")
    time.sleep(5)
    c.look(f"after-{first}", ids)


def cancel_waiting(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(8)
    c.look("b-waiting", ids)
    c.cancel("b", "golden capture: cancel the waiting execution")
    time.sleep(6)
    c.look("b-canceled", ids)
    c.answer("a")
    c.wait_status("a", {"SUCCEEDED"}, 120)
    time.sleep(10)
    c.look("after-a", ids)


def two_pipelines(c: Case, ids, names) -> None:
    c.trigger("p1-a", names[0])
    c.trigger("p2-a", names[1])
    c.wait_stage("p1-a")
    c.wait_stage("p2-a", timeout=120)
    c.trigger("p1-b", names[0])
    time.sleep(8)
    c.look("both-running", ids)


def absent(c: Case, ids, names) -> None:
    c.trigger("a", names[0])
    c.wait_stage("a")
    c.trigger("b", names[0])
    time.sleep(12)
    c.look("second-trigger", ids)


def template(limit_in_template) -> dict:
    tpl = {
        "schema": "v2", "id": "golden-hold" if limit_in_template is ABSENT else "golden-hold-limit",
        "metadata": {"name": "Golden hold", "description": "manual judgment then wait",
                     "owner": "golden@example.invalid", "scopes": ["global"]},
        "protect": False, "variables": [],
        "pipeline": {"parameterConfig": [], "triggers": [], "notifications": [], "stages": hold_stages(),
                     "limitConcurrent": limit_in_template, "keepWaitingPipelines": False},
    }
    if limit_in_template is ABSENT:
        del tpl["pipeline"]["limitConcurrent"]
        del tpl["pipeline"]["keepWaitingPipelines"]
    return tpl


def instance(app: str, name: str, tpl: dict) -> dict:
    return {"schema": "v2", "application": app, "name": name, "type": "templatedPipeline",
            "template": {"artifactAccount": "front50ArtifactCredentials",
                         "reference": f"spinnaker://{tpl['id']}", "type": "front50/pipelineTemplate"},
            "variables": {}, "exclude": [], "triggers": [], "parameterConfig": [], "notifications": [],
            "stages": []}


T_ABSENT = template(ABSENT)
T_TRUE = template(True)

CASES = {
    "basic": lambda: run("second-trigger-waits", "cqbasic", [hold("cqbasic", "hold", limitConcurrent=True)], basic),
    "terminal": lambda: run("first-ends-terminal", "cqterm", [hold("cqterm", "hold", limitConcurrent=True)],
                            after_terminal),
    "cancel-running": lambda: run("cancel-running-while-one-waits", "cqcancel",
                                  [hold("cqcancel", "hold", limitConcurrent=True)], after_cancel),
    "purge": lambda: run("third-trigger-keep-waiting-false", "cqpurge",
                         [hold("cqpurge", "hold", limitConcurrent=True, keepWaitingPipelines=False)], three),
    "keep": lambda: run("third-trigger-keep-waiting-true", "cqkeep",
                        [hold("cqkeep", "hold", limitConcurrent=True, keepWaitingPipelines=True)], three),
    "cancel-waiting": lambda: run("cancel-waiting", "cqcw", [hold("cqcw", "hold", limitConcurrent=True)],
                                  cancel_waiting),
    "two-pipelines": lambda: run("two-pipelines-same-app", "cqtwo",
                                 [hold("cqtwo", "hold-one", limitConcurrent=True),
                                  hold("cqtwo", "hold-two", limitConcurrent=True)], two_pipelines),
    "absent-plain": lambda: run("absent-plain", "cqabsent",
                                [hold("cqabsent", "hold", limitConcurrent=ABSENT, keepWaitingPipelines=ABSENT)],
                                absent),
    "absent-templated": lambda: run("absent-templated", "cqtpl", [instance("cqtpl", "hold-tpl", T_ABSENT)],
                                    absent, template=T_ABSENT),
    "templated-template-true": lambda: run("templated-limit-in-template-only", "cqtpl2",
                                           [instance("cqtpl2", "hold-tpl2", T_TRUE)], absent, template=T_TRUE),
}

if __name__ == "__main__":
    run_all(CASES, sys.argv[1:])
