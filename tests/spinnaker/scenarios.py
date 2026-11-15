"""Replaying recorded scenarios: the inputs the capture sent, run through the emulator.

Each function returns a :class:`Run`: the emulator's final execution plus what the local
sink received, next to the recorded counterparts, for ``test_conformance.py`` to compare.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from typing import Any

from mockyard.spinnaker.deployer import RecordingDeployer

from .harness import FIX, GITEA, Harness, exchange, fixture

TEMPLATE = exchange("gate-api/14-template-create.json")["request"]["body"]


@dataclass
class Run:
    name: str
    recorded: dict[str, Any]
    actual: dict[str, Any]
    webhooks: list[dict[str, Any]] = field(default_factory=list)
    recorded_webhooks: list[dict[str, Any]] = field(default_factory=list)
    echo: list[dict[str, Any]] = field(default_factory=list)
    recorded_echo: list[dict[str, Any]] = field(default_factory=list)
    polls: list[dict[str, Any]] = field(default_factory=list)


def serve_recorded_manifests(h: Harness, final: dict[str, Any]) -> None:
    """Serve every http/file artifact of a recorded run with the manifests Clouddriver read
    (``stage.outputs.manifests``: the fetched documents as they were, before evaluation and
    overrides), unless the scenario already served that path."""
    for stage in final["stages"]:
        ctx = stage["context"]
        art = ctx.get("manifestArtifact") or {}
        ref = str(art.get("reference") or "")
        fetched = (stage.get("outputs") or {}).get("manifests") or ctx.get("manifests")
        path = h.rewrite(ref).replace(h.sink.url, "")
        if art.get("type") == "http/file" and ref.startswith(GITEA) and fetched and \
                path not in h.sink.files:
            h.serve_manifests(ref, fetched)


def poller(h: Harness, execution_id: str, out: list[dict[str, Any]],
           stop: list[bool]) -> None:
    """Record every distinct status state (execution, stages, tasks), like the capture's
    1 s polling but at a high rate."""
    last = None
    while not stop:
        try:
            ex = h.gate.get(f"/pipelines/{execution_id}").json()
        except Exception:  # noqa: BLE001
            break
        state = status_state(ex)
        if state != last:
            out.append({"status": ex["status"], "stages": state[1]})
            last = state
        time.sleep(0.002)


def status_state(ex: dict[str, Any]) -> tuple[Any, ...]:
    stages = tuple((s["refId"], s["status"], tuple((t["name"], t["status"])
                                                  for t in s["tasks"]))
                   for s in ex["stages"])
    return ex["status"], stages


def run_pipeline(h: Harness, name: str, pipeline: dict[str, Any], trigger: dict[str, Any] | None,
                 recorded: dict[str, Any], *, template: dict[str, Any] | None = None,
                 hook_prefix: str = "/hook", poll: bool = False,
                 after_trigger: Any = None) -> Run:
    import threading

    h.ensure_app(pipeline.get("application", "refapp"))
    if template is not None:
        h.save_template(h.rewrite(template))
    h.save_pipeline(h.rewrite(pipeline))
    serve_recorded_manifests(h, recorded)
    start = len(h.sink.requests)
    polls: list[dict[str, Any]] = []
    stop: list[bool] = []
    eid = h.trigger(pipeline.get("application", "refapp"), pipeline["name"], trigger)
    thread = None
    if poll:
        thread = threading.Thread(target=poller, args=(h, eid, polls, stop), daemon=True)
        thread.start()
    if after_trigger is not None:
        after_trigger(h, eid)
    final = h.finish(eid)
    stop.append(True)
    if thread is not None:
        thread.join(5)
    received = h.sink.requests[start:]
    hooks = [r for r in received if r["path"].startswith(hook_prefix)]
    echo = [r for r in received if r["path"].startswith("/echo/")]
    return Run(name, recorded, final, hooks, [], echo, [], polls)


# ------------------------------------------------------------------------------ cases

FAILURE_CASES = sorted(p.name for p in (FIX / "failures").iterdir() if p.is_dir())


def failure_case(h: Harness, case: str) -> Run:
    base = f"failures/{case}"
    recorded = fixture(f"{base}/run-final.json")
    if case == "deploy-namespace-missing":
        return gate_ref_api_run(h, recorded, "r-by-name", case)
    pipeline = fixture(f"{base}/pipeline.json")
    trigger = exchange(f"{base}/02-trigger.json")["request"]["body"]
    template = TEMPLATE if pipeline.get("schema") == "v2" else None
    if template is not None:
        pipeline = {**pipeline, "application": "refapp",
                    "name": exchange(f"{base}/01-save-pipeline.json")["request"]["body"]["name"]}
    after = None
    if case == "cancel-mid-run":
        cancel = exchange(f"{base}/03-cancel.json")["request"]

        def after(h: Harness, eid: str) -> None:
            # The slow webhook blocks in its HTTP call (the sink never answers within the
            # read timeout); emulated time stands still meanwhile, so the parallel wait stage
            # is still running when the cancel arrives, whatever the machine speed.
            h.wait(lambda: any(s["refId"] == "1" and s["tasks"] and s["tasks"][0]["status"]
                               == "RUNNING" for s in h.gate.get(
                f"/pipelines/{eid}").json()["stages"]), "the webhook call in flight")
            reason = cancel["path"].split("reason=", 1)[1] if "reason=" in cancel["path"] \
                else None
            from urllib.parse import unquote_plus

            params = {"reason": unquote_plus(reason)} if reason else None
            assert h.gate.put(f"/pipelines/{eid}/cancel", params=params).status_code == 200

    run = run_pipeline(h, case, pipeline, trigger, recorded, template=template,
                       after_trigger=after)
    run.recorded_webhooks = fixture(f"{base}/run-webhook-requests.json")["requests"] \
        if (FIX / base / "run-webhook-requests.json").exists() else []
    run.recorded_echo = fixture(f"{base}/run-echo-events.json")["requests"]
    return run


def gate_ref_api_run(h: Harness, recorded: dict[str, Any], release: str, name: str) -> Run:
    """The gate-api ``ref-api`` pipeline: template 14 updated by 18, saved by 36, and
    namespace ``golden-ref-b`` missing in the cluster (exec-by-name/-by-id/...)."""
    h.emu.deployer = RecordingDeployer(namespaces={"target-a": {"golden-ref"},
                                                   "target-b": {"golden-ref"}})
    template = exchange("gate-api/18-template-update.json")["request"]["body"]
    pipeline = exchange("gate-api/36-save-templated-pipeline.json")["request"]["body"]
    trigger = {"type": "manual", "user": "golden-capture",
               "parameters": dict(recorded["trigger"]["parameters"])}
    run = run_pipeline(h, name, pipeline, trigger, recorded, template=template)
    run.recorded_echo = fixture("failures/deploy-namespace-missing/run-echo-events.json"
                                )["requests"]
    return run


def reference_run(h: Harness) -> Run:
    recorded = fixture("reference/run1-final.json")
    template = exchange("reference/01-template.json")["response"]["body"]
    template = {k: v for k, v in template.items() if k not in ("lastModifiedBy", "updateTs")}
    pipeline = fixture("reference/pipeline-instance.json")
    trigger = exchange("reference/04-run1-trigger.json")["request"]["body"]
    run = run_pipeline(h, "reference", pipeline, trigger, recorded, template=template,
                       poll=True)
    run.recorded_webhooks = fixture("reference/run1-webhook-requests.json")["requests"]
    run.recorded_echo = fixture("reference/run1-echo-events.json")["requests"]
    return run


def variant_runs(h: Harness, variant: str) -> list[Run]:
    base = FIX / "variants" / variant
    runs: list[Run] = []
    trig_files = sorted(p.name for p in base.glob("0*-*trigger.json"))
    save_files = sorted(p.name for p in base.glob("0*-*save*.json"))
    template = fixture(f"variants/{variant}/template.json") \
        if (base / "template.json").exists() else None
    if template is None and any(
            exchange(f"variants/{variant}/{s}")["request"]["body"].get("schema") == "v2"
            for s in save_files):
        template = TEMPLATE
    if variant in ("rerun",):
        h.emu.deployer = RecordingDeployer()
    for trig in trig_files:
        run_name = trig.split("-", 1)[1].removesuffix("-trigger.json")
        final_name = f"{run_name}-final.json" if (base / f"{run_name}-final.json").exists() \
            else "run1-final.json"
        recorded = fixture(f"variants/{variant}/{final_name}")
        prefix = trig.split("-", 1)[0]
        save = next((s for s in save_files if int(s.split("-", 1)[0]) == int(prefix) - 1),
                    save_files[0])
        pipeline = exchange(f"variants/{variant}/{save}")["request"]["body"]
        if variant.startswith("skip-expression"):
            serve_skip_manifests(h, variant, pipeline, recorded)
        body = exchange(f"variants/{variant}/{trig}")["request"]["body"]
        run = run_pipeline(h, f"{variant}/{run_name}", pipeline, body, recorded,
                           template=template if pipeline.get("schema") == "v2" else None)
        echo_file = base / f"{final_name.removesuffix('-final.json')}-echo-events.json"
        if echo_file.exists():
            run.recorded_echo = json.loads(echo_file.read_text())["requests"]
        hooks = base / f"{final_name.removesuffix('-final.json')}-webhook-requests.json"
        if hooks.exists():
            run.recorded_webhooks = json.loads(hooks.read_text())["requests"]
        runs.append(run)
    return runs


def serve_skip_manifests(h: Harness, variant: str, pipeline: dict[str, Any],
                         recorded: dict[str, Any]) -> None:
    """The capture's artifact template with its name and namespace filled in (c_variants)."""
    text = (FIX / "variants" / variant / "artifact-manifest-template.yaml").read_text()
    by_ref = {s["refId"]: s for s in recorded["stages"]}
    for stage in pipeline["stages"]:
        art = stage.get("manifestArtifact") or {}
        if art.get("type") == "http/file":
            name = art["name"].rsplit("/", 1)[-1].removesuffix(".yaml")
            ns = by_ref[stage["refId"]]["context"]["manifests"][0]["metadata"]["namespace"]
            body = text.replace("NAME", name).replace("namespace: golden-expr\n",
                                                      f"namespace: {ns}\n")
            h.serve_manifests(art["reference"], body)


def expression_case(h: Harness, case: str) -> Run:
    base = "expressions"
    recorded = fixture(f"{base}/{case}-final.json")
    pipeline = fixture(f"{base}/pipeline-{case}.json")
    names = {"corpus": "02-trigger-corpus.json",
             "expr-fail-on-failed": "04-trigger-expr-fail-on-failed.json",
             "expr-lenient-fields": "06-trigger-expr-lenient-fields.json",
             "expr-template": "09-trigger-expr-template.json"}
    trigger = exchange(f"{base}/{names[case]}")["request"]["body"]
    template = fixture(f"{base}/template-expr.json") if case == "expr-template" else None
    # The corpus probes expressions outside the supported subset on purpose (an unknown
    # method): run it anyway, as real Orca would, instead of refusing the trigger.
    h.emu.config.strict = False
    run = run_pipeline(h, case, pipeline, trigger, recorded, template=template)
    run.recorded_webhooks = fixture(f"{base}/{case}-webhook-requests.json")["requests"]
    return run


def copy_json(value: Any) -> Any:
    return copy.deepcopy(value)


# ----------------------------------------------------------------- session 2 (stages/)

STAGE_GROUPS = ("check-preconditions", "wait", "manual-judgment", "patch-manifest",
                "delete-manifest", "find-artifacts-from-resource", "pipeline", "bake-manifest")


def stage_cases(group: str) -> list[str]:
    return sorted(p.name for p in (FIX / "stages" / group).iterdir() if p.is_dir())


def _numbered(base: str, suffix: str) -> str | None:
    found = sorted(p.name for p in (FIX / base).glob(f"[0-9][0-9]-{suffix}.json"))
    return found[0] if found else None


RECORDED_REPO = "http://gitea.harness-system.svc.cluster.local:3000/harness/golden-kustomize.git"


def repository_files(base: str) -> tuple[str, dict[str, str]]:
    """The kustomize tree a bake case used: (recorded commit, files)."""
    own = FIX / base / "repository-files-at-commit.json"
    path = own if own.exists() else FIX / base.rsplit("/", 1)[0] / "repository-files.json"
    data = json.loads(path.read_text())
    return str(data["commit"]), dict(data["files"])


def with_git(value: Any, git: tuple[str, str, str] | None) -> Any:
    """Point the recorded Gitea repository and commit at the GHES emulator's copy."""
    if git is None:
        return value
    recorded_commit, url, sha = git
    text = json.dumps(value).replace(RECORDED_REPO, url).replace(recorded_commit, sha)
    return json.loads(text)


def stage_case(h: Harness, group: str, case: str, *, after_trigger: Any = None,
               git: tuple[str, str, str] | None = None) -> Run:
    """A session-2 case (``stages/<group>/<case>/``): the recorded pipeline (or template
    instance plus ``template.json``) saved and triggered with the recorded body."""
    base = f"stages/{group}/{case}"
    recorded = fixture(f"{base}/run-final.json")
    pipeline = fixture(f"{base}/pipeline.json")
    template = fixture(f"{base}/template.json") if (FIX / base / "template.json").exists() \
        else None
    pipeline, template = with_git(pipeline, git), with_git(template, git)
    trig = _numbered(base, "trigger")
    assert trig is not None, base
    body = exchange(f"{base}/{trig}")["request"]["body"]
    INTERACTION_RESPONSES.clear()
    CHILDREN.clear()
    if group == "composite":
        # The child the template's pipeline stage runs: built by pocs/golden/r_composite.py
        # (plain_pipeline("legacy-child", [wait 2 s], parameterConfig release)), not saved
        # as a fixture.
        h.ensure_app("refapp")
        saved = h.save_pipeline({
            "application": "refapp", "name": "legacy-child", "keepWaitingPipelines": False,
            "limitConcurrent": False, "triggers": [], "notifications": [],
            "parameterConfig": [{"name": "release", "default": ""}],
            "stages": [{"refId": "1", "requisiteStageRefIds": [], "type": "wait",
                        "name": "Child wait", "waitTime": 2}]})
        old_id = pipeline["variables"]["childPipelineId"]
        pipeline = json.loads(json.dumps(pipeline).replace(old_id, saved["id"]))
        CHILDREN["config"] = saved
    if (FIX / base / "child-pipeline.json").exists():
        # stages/pipeline: the child config is saved first; the parent's stage names it by
        # its (new) Front50 id.
        h.ensure_app(pipeline.get("application", "refapp"))
        saved = h.save_pipeline(h.rewrite(fixture(f"{base}/child-pipeline.json")))
        old_id = recorded["stages"][0]["context"]["pipeline"]
        pipeline = json.loads(json.dumps(pipeline).replace(old_id, saved["id"]))
        CHILDREN["config"] = saved
    if after_trigger is None:
        after_trigger = interactions(base, case)
    run = run_pipeline(h, f"{group}/{case}", pipeline, body, recorded, template=template,
                       after_trigger=after_trigger)
    hooks = FIX / base / "run-webhook-requests.json"
    run.recorded_webhooks = json.loads(hooks.read_text())["requests"] if hooks.exists() else []
    run.recorded_echo = fixture(f"{base}/run-echo-events.json")["requests"]
    return run


CHILDREN: dict[str, Any] = {}
"""stages/pipeline: the saved child config of the last case."""

INTERACTION_RESPONSES: dict[str, Any] = {}
"""The emulator's answers to the recorded interactions of the last ``interactions`` run,
by exchange file name."""

HOLD = {"skip-remaining-wait": ("Long wait", 6.3),
        "cancel-parent-while-child-runs": ("Run child", 9.0)}
"""Case -> (stage to wait for, emulated seconds into the run to hold time at, reached before
acting). Other cases act as soon as the stage's task runs (a judgment waits for the PATCH
whatever the time)."""


def interactions(base: str, case: str) -> Any:
    """Replays the exchanges a case recorded after its trigger (``03-...``, ``04-...``): a
    ``GET`` of the execution, a ``PATCH`` of a stage (skip wait, judgment, sent with the
    recorded headers), a ``PUT .../cancel``. Emulated time is held (``VirtualClock.limit``)
    from the trigger until the last interaction went through, while the stage they act on
    is RUNNING."""
    trig = _numbered(base, "trigger") or "02-"
    files = sorted(p.name for p in (FIX / base).glob("[0-9][0-9]-*.json")
                   if int(p.name[:2]) > int(trig[:2]) and "-executions-" not in p.name)
    if not files:
        return None
    stage_name, hold = HOLD.get(case, (None, 0.0))

    def run(h: Harness, eid: str) -> None:
        from urllib.parse import parse_qsl, urlsplit

        clock = h.clock
        start = clock.now()
        clock.limit = start + (hold or 6.0)
        try:
            def running_stage() -> Any:
                ex = h.gate.get(f"/pipelines/{eid}").json()
                cands = [s for s in ex["stages"] if s["status"] == "RUNNING"
                         and any(t["status"] == "RUNNING" for t in s["tasks"])
                         and (stage_name is None or s["name"] == stage_name)]
                return cands[0] if cands and clock.now() >= start + hold - 1.0 else None

            stage = h.wait(running_stage, f"{case}: the stage to act on")
            for name in files:
                req = exchange(f"{base}/{name}")["request"]
                if req["method"] == "GET":
                    resp = h.gate.get(f"/pipelines/{eid}")
                elif req["method"] == "PATCH":
                    headers = {k: v for k, v in req["headers"]
                               if k.lower().startswith("x-spinnaker")}
                    resp = h.gate.patch(f"/pipelines/{eid}/stages/{stage['id']}",
                                        json=req["body"], headers=headers)
                elif req["method"] == "PUT" and req["path"].split("?")[0].endswith("/cancel"):
                    params = dict(parse_qsl(urlsplit(req["path"]).query))
                    resp = h.gate.put(f"/pipelines/{eid}/cancel", params=params or None)
                else:
                    raise AssertionError(f"no replay for {base}/{name}")
                INTERACTION_RESPONSES[name] = resp
        finally:
            clock.limit = None

    return run


def composite_isolated(h: Harness, case: str) -> Run:
    """stages/composite/<case>: the template's checkPreconditions stage (and its wait,
    re-attached after it), the only parts whose stage types the emulator implements."""
    base = f"stages/composite/{case}"
    recorded = fixture(f"{base}/run-final.json")
    template = copy.deepcopy(fixture(f"{base}/template.json"))
    keep = []
    for st in template["pipeline"]["stages"]:
        if st["type"] == "checkPreconditions":
            keep.append(st)
        elif st["type"] == "wait":
            keep.append({**st, "requisiteStageRefIds": ["check"]})
    template["pipeline"]["stages"] = keep
    pipeline = fixture(f"{base}/pipeline.json")
    body = exchange(f"{base}/03-trigger.json")["request"]["body"]
    run = run_pipeline(h, f"composite/{case}", pipeline, body, recorded, template=template)
    return run
