"""Session 2 helpers: one recorded execution per scenario folder, plus stage builders.

Every case folder gets: pipeline.json (input), numbered Gate exchanges (save, trigger, any
interaction such as judgment or cancel), run-polling.json (one entry per 1 s poll, stage ids and
parentStageId included), run-final.json, run-echo-events.json, run-webhook-requests.json and,
when namespaces are given, run-objects-<ns>.yaml before/after.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable

os.environ.setdefault("GOLDEN_POLL_IDS", "1")

import common  # noqa: E402
from common import APP, ensure_namespace, manual_trigger  # noqa: E402
from lib import SINK_SVC, Capture, objects_yaml, session  # noqa: E402

KINDS = "rollouts.argoproj.io,virtualservices.networking.istio.io,service,configmap,secret,deployment,replicaset"


def stage(ref: str, type_: str, name: str, requisite: list[str] | None = None, **fields: Any) -> dict:
    return {"refId": ref, "requisiteStageRefIds": requisite or [], "type": type_, "name": name, **fields}


def wait(ref: str, name: str, seconds: Any = 1, requisite: list[str] | None = None, **extra: Any) -> dict:
    return stage(ref, "wait", name, requisite, waitTime=seconds, **extra)


def webhook(ref: str, name: str, path: str, requisite: list[str] | None = None, **extra: Any) -> dict:
    fields = {"url": f"{SINK_SVC}{path}", "method": "POST", "payload": {"stage": name},
              "waitForCompletion": False, "statusUrlResolution": "getMethod"}
    fields.update(extra)
    return stage(ref, "webhook", name, requisite, **fields)


def expr(expression: Any, failure: str | None = None, fail_pipeline: bool | None = True) -> dict:
    pre: dict[str, Any] = {"type": "expression", "context": {"expression": expression}}
    if failure is not None:
        pre["context"]["failureMessage"] = failure
    if fail_pipeline is not None:
        pre["failPipeline"] = fail_pipeline
    return pre


def check(ref: str, name: str, preconditions: list[dict], requisite: list[str] | None = None,
          **extra: Any) -> dict:
    return stage(ref, "checkPreconditions", name, requisite, preconditions=preconditions, **extra)


def k8s(ref: str, type_: str, name: str, account: str = "target-a", requisite: list[str] | None = None,
        **fields: Any) -> dict:
    return stage(ref, type_, name, requisite, account=account, cloudProvider="kubernetes", **fields)


def params(*names: str, **defaults: str) -> list[dict]:
    out = [{"name": n, "default": "", "required": False} for n in names]
    out += [{"name": n, "default": v, "required": False} for n, v in defaults.items()]
    return out


def run_case(folder: str, pipeline: dict, trigger_params: dict | None = None, *,
             namespaces: list[str] | None = None, kinds: str = KINDS,
             during: Callable[[Capture, str], None] | None = None, setup: Callable[[Capture], None] | None = None,
             template: dict | None = None, timeout: float = 900, full_snapshots: bool = False,
             extra_trigger: dict | None = None) -> dict:
    """Save `pipeline` (plain or templated instance), trigger it and record everything."""
    for ns in namespaces or []:
        ensure_namespace(ns)
    with session(folder) as cap:
        common.ensure_app(cap)
        if template is not None:
            cap.save("template.json", template)
            common.ensure_template(cap, template)
        if setup:
            setup(cap)
        cap.save("pipeline.json", pipeline)
        common.save_and_wait(cap, pipeline, record="save-pipeline")
        for ns in namespaces or []:
            cap.save(f"before-objects-{ns}.yaml", objects_yaml(ns, kinds))
        seq = cap.sink_seq()
        trig = manual_trigger(**(trigger_params or {}))
        trig.update(extra_trigger or {})
        ex = cap.trigger(APP, pipeline["name"], trig, record="trigger")
        if during:
            during(cap, ex)
        final = cap.poll(ex, name="run", timeout=timeout, full_snapshots=full_snapshots)
        time.sleep(3)
        cap.hook_requests(seq, "run")
        cap.echo_events(ex, seq, "run")
        for ns in namespaces or []:
            cap.save(f"run-objects-{ns}.yaml", objects_yaml(ns, kinds))
        cap.finish(extra={"execution": ex, "status": final.get("status")})
        return final


def wait_stage_status(cap: Capture, ex: str, stage_name: str, status: str = "RUNNING",
                      timeout: float = 300) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = cap.gate.get(f"/pipelines/{ex}").json()
        for st in body.get("stages", []):
            if st.get("name") == stage_name and st.get("status") == status:
                return st
        time.sleep(1)
    raise RuntimeError(f"stage {stage_name} never {status}")


def run_all(table: dict[str, Callable[[], Any]], names: list[str]) -> None:
    for name in names or list(table):
        print("== case", name, flush=True)
        try:
            table[name]()
        except Exception as exc:  # keep going; the failure is visible in the log
            print(f"!! case {name} failed: {exc!r}", flush=True)
