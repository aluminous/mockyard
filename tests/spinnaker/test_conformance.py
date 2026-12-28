"""Conformance with the Spinnaker 1.25.4 recordings (fixtures/spinnaker/1.25.4/).

Every recorded scenario's inputs are replayed through the emulator (sink behaviour from the
replica in ``sink.py``, deploys through a ``RecordingDeployer``) and the outputs are compared
with the recording after the normalisation in ``normalize.py``. Waivers live in
``conformance.py`` only. Run ``pytest tests/spinnaker/test_conformance.py -rA`` to see the
per-group pass/waive counts printed by ``test_report``.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest
import yaml

from mockyard.spinnaker.deployer import RecordingDeployer
from mockyard.spinnaker.model import COMPLETED

from . import scenarios as S
from .conformance import compare_execution, explain, stage_statuses
from .harness import FIX, Harness, exchange, fixture, running
from .normalize import compare, normalize

RESULTS: dict[str, list[tuple[str, int, int, int]]] = {}
"""group -> [(name, matched, leaves, waived)] for the report."""


def record(group: str, name: str, c: Any) -> None:
    RESULTS.setdefault(group, []).append((name, c.matched, c.leaves, len(c.waived)))


SCALE = 0.005


@pytest.fixture
def h() -> Any:
    with running(scale=SCALE) as harness:
        yield harness


# ------------------------------------------------------------------- reference run


def is_subsequence(needle: list[Any], hay: list[Any]) -> bool:
    it = iter(hay)
    return all(any(x == y for y in it) for x in needle)


def _dedupe(seq: list[Any]) -> list[Any]:
    out: list[Any] = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    return out


def check_polling(states: list[Any], want: list[Any]) -> None:
    assert is_subsequence(_dedupe([s[0] for s in want]), _dedupe([s[0] for s in states]))
    refs = list(dict.fromkeys(st[0] for s in want for st in s[1]))

    def of(ref: str, seq: list[Any]) -> list[Any]:
        # synthetic stages exist only from their parent's start on
        return _dedupe([next(x for x in s[1] if x[0] == ref) for s in seq
                        if any(x[0] == ref for x in s[1])])

    for ref in refs:
        w = of(ref, want)
        g = of(ref, states)
        assert is_subsequence(w, g), (ref, w, g)
    RESULTS.setdefault("polling sequences", []).append(
        ("states", len(want), len(want), 0))


def recorded_states(path: str) -> list[tuple[Any, ...]]:
    polls = fixture(path)["polls"]
    return [(p["status"], tuple((s["refId"], s["status"], tuple(tuple(t) for t in s["tasks"]))
                               for s in p["stages"])) for p in polls]


def test_reference_run(h: Harness) -> None:
    run = S.reference_run(h)
    c = compare_execution(run.recorded, run.actual, "reference")
    record("reference: final execution", "run1-final", c)
    assert not c.diffs, explain(c)
    # Polling sequence: per stage (parallel stages do not move in lockstep), every
    # recorded state of the stage and of the execution occurs in the emulator, in order.
    check_polling(h.states[run.actual["id"]], recorded_states("reference/run1-polling.json"))
    # Intermediate snapshots: the first (all NOT_STARTED, pre-pass evaluated context).
    first = fixture("reference/run1-snapshots/001-t0000.00-RUNNING.json")
    c = compare(first["stages"], h.first_snapshots[run.actual["id"]]["stages"])
    record("reference: snapshots", "001 (creation)", c)
    assert not c.diffs, explain(c)
    check_webhooks(run)
    check_echo(run, "reference")


def check_webhooks(run: S.Run) -> None:
    rec = [r for r in run.recorded_webhooks if r["path"].startswith("/hook")]
    act = run.webhooks
    assert [r["path"] for r in act] == [r["path"] for r in rec]
    for r_rec, r_act in zip(rec, act, strict=True):
        # h11 (httpx) always writes Host first (RFC 7230 advice); OkHttp writes it after the
        # body headers. Waived: Host's position; the order of all other headers is compared.
        names_rec = [k for k, _ in r_rec["headers"] if k != "Host"]
        names_act = [k for k, _ in r_act["headers"] if k != "Host"]
        assert names_act == names_rec, (names_rec, names_act)
        hdr_rec = normalize({k: v for k, v in r_rec["headers"]})
        hdr_act = normalize({k: v for k, v in r_act["headers"]})
        for skip in ("Host", "Content-Length"):
            hdr_rec.pop(skip, None)
            hdr_act.pop(skip, None)
        assert hdr_act == hdr_rec
        assert r_act["method"] == r_rec["method"] and r_act["query"] == r_rec["query"]
        c = compare(r_rec.get("bodyJson"), r_act.get("bodyJson"))
        record("webhook requests", f"{run.name} {r_rec['path']}", c)
        assert not c.diffs, explain(c)
        if r_rec.get("bodyIsJson"):
            # compact JSON, payload keys in Java HashMap order
            assert list(r_act["bodyJson"]) == list(r_rec["bodyJson"])
            assert ", " not in r_act["bodyText"][:2] and r_act["bodyText"].startswith("{")


def echo_identity(req: dict[str, Any]) -> tuple[str, str | None, str | None]:
    body = req["bodyJson"]
    if "payload" in body:
        body = body["payload"]
    details = body["details"] if isinstance(body["details"], dict) else json.loads(
        body["details"])
    content = body.get("content")
    content = content if isinstance(content, dict) else (json.loads(content) if content else {})
    return details["type"], content.get("name"), content.get("taskName")


ECHO_RACES: dict[str, tuple[set[str], set[str] | None]] = {
    "deploy-namespace-missing": ({"Deploy to account A"}, {"promoteOutputs",
                                                           "waitForManifestToStabilize"}),
    "skip-expression-evaluation/trigger.json": ({"Artifact skip=True", "Artifact skip=False"},
                                                None),
}
"""Events of a stage still racing the failure of its sibling (see SCENARIO_WAIVERS)."""


def check_echo(run: S.Run, group: str) -> None:
    """Per endpoint: the same events (type, stage, task) as recorded, as a multiset."""
    stages, tasks = ECHO_RACES.get(run.name, (set(), set()))

    def keep(ident: tuple[str, str | None, str | None]) -> bool:
        if ident[1] not in stages:
            return True
        if tasks is None:
            return ident[0] not in ("orca:stage:failed",) and not (
                ident[2] or "").endswith(("monitorDeploy", "promoteOutputs"))
        if ident[2] is None:
            # its cancellation event came after the recorded window closed
            return ident[0] != "orca:stage:failed"
        return ident[2].split(".")[-1] not in tasks

    for ep in ("plain", "wrap", "flatten", "toggle"):
        rec = Counter(i for i in (echo_identity(r) for r in run.recorded_echo
                                  if r["path"] == f"/echo/{ep}/" and "bodyJson" in r)
                      if keep(i))
        act = Counter(i for i in (echo_identity(r) for r in run.echo
                                  if r["path"] == f"/echo/{ep}/") if keep(i))
        if not rec:
            continue
        if not any(i[0] in ("orca:pipeline:complete", "orca:pipeline:failed") for i in rec):
            # the capture's Echo window closed before the end of the run: subset only
            assert not (rec - act), (ep, rec - act)
        else:
            assert act == rec, (ep, rec - act, act - rec)
        RESULTS.setdefault("echo events", []).append(
            (f"{run.name} /{ep}", sum(rec.values()), sum(rec.values()), 0))


# ------------------------------------------------------------------- failures


@pytest.mark.parametrize("case", S.FAILURE_CASES)
def test_failure_case(case: str) -> None:
    with running(scale=SCALE) as h:
        run = S.failure_case(h, case)
    c = compare_execution(run.recorded, run.actual, case)
    record("failures", case, c)
    assert not c.diffs, explain(c)
    if case not in ("deploy-namespace-missing",):
        assert stage_statuses(run.actual) == stage_statuses(run.recorded)
    else:
        rec = stage_statuses(run.recorded)
        act = stage_statuses(run.actual)
        assert act["deployB"] == rec["deployB"] and act["webhook"] == rec["webhook"]
        assert act["deployA"][0] == "CANCELED"  # recorded RUNNING then CANCELED (exec-by-id)
    if run.recorded_webhooks and case not in ("webhook-500-default",) and \
            not case.startswith(("webhook-500", "webhook-unknown")):
        check_webhooks(run)
    if case.startswith(("webhook-500", "webhook-unknown")):
        # retried every ~10 s until the 5-minute timeout: 30 attempts
        attempts = [r for r in run.webhooks]
        rec = [r for r in run.recorded_webhooks if r["path"].startswith("/hook")]
        if rec:
            assert abs(len(attempts) - len(rec)) <= 1, (len(attempts), len(rec))
    check_echo(run, "failures")


# ------------------------------------------------------------------- variants

VARIANTS = sorted(p.name for p in (FIX / "variants").iterdir() if p.is_dir())


@pytest.mark.parametrize("variant", VARIANTS)
def test_variant(variant: str) -> None:
    with running(scale=SCALE) as h:
        runs = S.variant_runs(h, variant)
        deployer = h.emu.deployer
    assert runs
    for run in runs:
        c = compare_execution(run.recorded, run.actual, run.name)
        record("variants", run.name, c)
        assert not c.diffs, explain(c)
        if run.recorded_webhooks:
            check_webhooks(run)
        check_echo(run, "variants")
    check_objects(variant, deployer)


def objects_files(variant: str) -> list[Any]:
    return sorted((FIX / "variants" / variant).glob("*-objects*.yaml"))


def check_objects(variant: str, deployer: Any) -> None:
    """Applied objects: labels, annotations (incl. last-applied), names and references."""
    if not isinstance(deployer, RecordingDeployer):
        return
    files = [f for f in objects_files(variant) if not f.name.startswith("before")]
    if not files:
        return
    # objects accumulate: compare the state after the last run
    last_run = sorted({f.name.split("-objects")[0] for f in files})[-1]
    for path in [f for f in files if f.name.startswith(last_run)]:
        compare_objects(path, deployer, f"variants/{variant}/{path.name}")


def compare_objects(path: Any, deployer: RecordingDeployer, name: str) -> None:
    recorded = []
    for doc in yaml.safe_load_all(path.read_text()):
        if doc:
            recorded += doc.get("items", [doc])
    applied = {}
    for objs in deployer.objects.values():
        for (kind, ns, obj_name), obj in objs.items():
            applied[(kind, ns, obj_name)] = obj
    for obj in recorded:
        md = obj["metadata"]
        if obj["kind"] in ("ReplicaSet", "Pod") or md["name"] == "kube-root-ca.crt":
            continue  # created by controllers / the cluster, not by Spinnaker
        key = (obj["kind"], md.get("namespace", ""), md["name"])
        assert key in applied, (key, sorted(applied))
        mine = applied[key]
        want = {"labels": md.get("labels"), "annotations": {
            k: v for k, v in (md.get("annotations") or {}).items()
            if k != "deployment.kubernetes.io/revision"}}
        got = {"labels": mine["metadata"].get("labels"),
               "annotations": mine["metadata"].get("annotations")}
        c = compare(want, got)
        record("applied objects", f"{name} {obj['kind']}/{md['name']}", c)
        assert not c.diffs, explain(c)
        tmpl = (obj.get("spec") or {}).get("template")
        if tmpl:
            mt = mine["spec"]["template"]
            c = compare({"labels": tmpl["metadata"].get("labels"),
                         "annotations": tmpl["metadata"].get("annotations")},
                        {"labels": mt["metadata"].get("labels"),
                         "annotations": mt["metadata"].get("annotations")})
            record("applied objects", f"{name} {obj['kind']}/{md['name']} template", c)
            assert not c.diffs, explain(c)
            if obj["kind"] == "Deployment":
                spec = tmpl["spec"]["containers"][0]
                m = mt["spec"]["containers"][0]
                assert [e.get("valueFrom") for e in m["env"]] == \
                    [e.get("valueFrom") for e in spec["env"]]
                assert m["envFrom"] == spec["envFrom"]
                assert mt["spec"]["volumes"][0]["configMap"]["name"] == \
                    tmpl["spec"]["volumes"][0]["configMap"]["name"]


def test_reference_objects(h: Harness) -> None:
    S.reference_run(h)
    deployer = h.emu.deployer
    assert isinstance(deployer, RecordingDeployer)
    compare_objects(FIX / "reference" / "run1-objects-golden-ref.yaml", deployer,
                    "reference/run1 (target-a)")
    compare_objects(FIX / "reference" / "run1-objects-golden-ref-b.yaml", deployer,
                    "reference/run1 (target-b)")


# ------------------------------------------------------------------- expressions

EXPR_CASES = ["corpus", "expr-fail-on-failed", "expr-lenient-fields", "expr-template"]


@pytest.mark.parametrize("case", EXPR_CASES)
def test_expression_execution(case: str) -> None:
    # expr-lenient-fields races a 1 s wait against the sibling cancellation: a coarser scale
    # keeps the emulator's fixed overheads small relative to the wait.
    with running(scale=0.05) as h:
        run = S.expression_case(h, case)
    c = compare_execution(run.recorded, run.actual, case)
    record("expressions", case, c)
    assert not c.diffs, explain(c)
    assert stage_statuses(run.actual) == stage_statuses(run.recorded)
    hooks = [r for r in run.recorded_webhooks if r["method"] == "POST"]
    mine = [r for r in run.webhooks if r["method"] == "POST"]
    assert len(mine) == len(hooks)
    for a, b in zip(hooks, mine, strict=True):
        c = compare(a["bodyJson"], b["bodyJson"])
        record("webhook requests", f"{case} {a['path']}", c)
        assert not c.diffs, explain(c)
        assert [k for k, _ in a["headers"] if k != "Host"] == \
            [k for k, _ in b["headers"] if k != "Host"]


def test_gate_evaluate_expression() -> None:
    """``GET /pipelines/{id}/evaluateExpression`` for all 160 recorded corpus expressions."""
    with running(scale=0.05) as h:
        _evaluate_expressions(h)


def _evaluate_expressions(h: Harness) -> None:
    run = S.expression_case(h, "corpus")
    eid = run.actual["id"]
    entries = [e for e in fixture("expressions/corpus.json")["entries"]
               if "gateEvaluateExpression" in e]
    assert len(entries) == 160
    matched = 0
    failures = []
    for e in entries:
        resp = h.gate.get(f"/pipelines/{eid}/evaluateExpression",
                          params={"expression": h.rewrite(e["expression"])})
        rec = e["gateEvaluateExpression"]
        if resp.status_code != rec["httpStatus"]:
            failures.append((e["id"], resp.status_code))
            continue
        c = compare(rec["body"], resp.json())
        if c.diffs:
            failures.append((e["id"], [str(d) for d in c.diffs[:2]]))
        else:
            matched += 1
    RESULTS.setdefault("gate evaluateExpression", []).append(
        ("corpus", matched, len(entries), 0))
    assert not failures, failures[:10]


# ------------------------------------------------------------------- github artifact


def test_github_artifact_through_ghes(tmp_path: Any) -> None:
    """``github/file`` from the in-process GHES emulator: the requests Clouddriver sent
    (``github-artifact/ghes-requests.json``) and the deploy result."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git not installed")
    from .ghes_helper import ghes_with_manifest

    recorded = fixture("github-artifact/run-final.json")
    with ghes_with_manifest(tmp_path, recorded) as (ghes_url, token, seen, sha), \
            running(scale=SCALE) as h:
        from mockyard.spinnaker.config import ArtifactAccount

        h.emu.config.accounts.artifacts += [ArtifactAccount("ghes", "github", token=token),
                                            ArtifactAccount("ghes-raw", "github", token=token,
                                                            use_content_api=True)]
        pipeline = fixture("github-artifact/pipeline.json")
        text = json.dumps(pipeline).replace("http://host.containers.internal:18089", ghes_url)
        text = text.replace(recorded["stages"][0]["context"]["manifestArtifact"]["version"], sha)
        pipeline = json.loads(text)
        trigger = exchange("github-artifact/02-trigger.json")["request"]["body"]
        run = S.run_pipeline(h, "github-artifact", pipeline, trigger, recorded)
    assert run.actual["status"] == "SUCCEEDED", stage_statuses(run.actual)
    rec_reqs = fixture("github-artifact/ghes-requests.json")["requests"]
    assert len(seen) == len(rec_reqs)
    # Host position waived (h11 writes it first)
    rec_sha = fixture("github-artifact/ghes-requests.json")["commit"]
    want = sorted((r["method"], r["path"].split("?")[0].replace("acme/empty", "R").replace(
                   rec_sha, "SHA"),
                   tuple(k for k, _ in r["headers"] if k != "Host")) for r in rec_reqs)
    got = sorted((r["method"], r["path"].split("?")[0].replace(r["repo"], "R").replace(
                  sha, "SHA"),
                  tuple(k for k in r["header_names"] if k != "Host")) for r in seen)
    assert got == want
    for r in seen:
        assert r["headers"]["User-Agent"] == "okhttp/2.7.5"
        assert r["headers"]["Authorization"] == f"token {token}"
    c = compare_execution(recorded, run.actual, "github-artifact")
    record("github artifact", "run", c)
    leftovers = [d for d in c.diffs if "golden.example/revision" not in d.path]
    assert not leftovers, explain(c)


# ------------------------------------------------------------------- Gate API replay


GATE_WAIVED = {
    "09-applications-after-orphan-save.json": "applications derived by Clouddriver from the "
    "capture cluster's monikers (coredns, gitea, ...); the emulator has no such objects",
    "13-applications.json": "same: Clouddriver-derived applications of the capture cluster",
    "15-template-list.json": "Front50 1.25 lists extra 'latest'/digest copies of a template "
    "(versioning artefacts); the emulator lists the latest and each tag once",
    "22-template-versions.json": "same Front50 versioning copies",
    "32-template-v1-list.json": "same Front50 versioning copies",
}
GATE_BODY_SHAPE_ONLY = {
    "48-executions-list.json", "49-executions-limit-1.json",
    "51-executions-statuses-terminal-running.json", "52-executions-expand-false.json",
    "54-execution-get.json",
}
"""Executions whose content depends on timing (deployA RUNNING vs CANCELED, see
deploy-namespace-missing): compared by ids, statuses and stage statuses."""


def _send(h: Harness, req: dict[str, Any], path: str, ids: dict[str, str]) -> Any:
    body = req.get("body")
    if isinstance(body, dict | list):
        text = json.dumps(body)
        for old, new in ids.items():
            text = text.replace(old, new)
        body = json.loads(text)
    method = req["method"]
    if body is None:
        return h.gate.request(method, path)
    if isinstance(body, str):
        return h.gate.request(method, path, content=body.encode(),
                              headers={"content-type": "application/json"})
    return h.gate.request(method, path, json=h.rewrite(body))


def _pair_ids(rec: Any, act: Any, out: dict[str, str]) -> None:
    if isinstance(rec, dict) and isinstance(act, dict):
        for key in ("id", "ref"):
            if isinstance(rec.get(key), str) and isinstance(act.get(key), str):
                out[rec[key].rsplit("/", 1)[-1]] = act[key].rsplit("/", 1)[-1]
        for k in rec:
            if k in act:
                _pair_ids(rec[k], act[k], out)
    elif isinstance(rec, list) and isinstance(act, list):
        for a, b in zip(rec, act, strict=False):
            _pair_ids(a, b, out)


def test_gate_api_replay() -> None:
    files = sorted(p.name for p in (FIX / "gate-api").glob("[0-9][0-9]-*.json"))
    ids: dict[str, str] = {}
    executions: list[str] = []
    results: list[tuple[str, str]] = []
    # 0.05: the slow webhook (90 s) must still be running when the cancel arrives
    with running(scale=0.05) as h:
        h.emu.deployer = RecordingDeployer(namespaces={"target-a": {"golden-ref"},
                                                       "target-b": {"golden-ref"}})
        from mockyard.spinnaker.config import ArtifactAccount

        # The capture's artifact accounts (gate-api/05), in its order.
        h.emu.config.accounts.artifacts = [
            ArtifactAccount("embedded-artifact", "embedded"),
            ArtifactAccount("docker-registry", "docker"),
            ArtifactAccount("kubernetes", "kubernetes"),
            ArtifactAccount("gitea", "gitrepo"),
            ArtifactAccount("no-auth-http-account", "http"),
            ArtifactAccount("custom-artifact", "custom"),
            ArtifactAccount("ghes", "github"), ArtifactAccount("ghes-raw", "github")]
        S.serve_recorded_manifests(h, fixture("gate-api/exec-by-name-final.json"))
        for name in files:
            ex = exchange(f"gate-api/{name}")
            req, resp_rec = ex["request"], ex["response"]
            path = req["path"]
            for old, new in ids.items():
                path = path.replace(old, new)
            if name.startswith("59-"):
                if not executions:
                    results.append((name, "no execution to cancel"))
                    continue
                eid = executions[-1]
                h.wait(lambda eid=eid: any(s["status"] == "RUNNING" for s in h.gate.get(
                    f"/pipelines/{eid}").json()["stages"]), "slow webhook running")
                path = f"/pipelines/{eid}/cancel?reason=" + path.split("reason=", 1)[1]
            resp = _send(h, req, path, ids)
            if resp.status_code != resp_rec["status"]:
                results.append((name, f"status {resp.status_code} != {resp_rec['status']}: "
                                      f"{resp.text[:300]}"))
                continue
            ctype_rec = dict(resp_rec["headers"]).get("content-type")
            ctype = resp.headers.get("content-type")
            if (ctype_rec is None) != (ctype is None) or (ctype_rec and ctype_rec != ctype):
                results.append((name, f"content-type {ctype!r} != {ctype_rec!r}"))
            for header in ("x-content-type-options", "cache-control", "x-frame-options",
                           "access-control-allow-origin"):
                if dict(resp_rec["headers"]).get(header) != resp.headers.get(header):
                    results.append((name, f"header {header}"))
            body = resp.json() if resp.content and "json" in (ctype or "") else None
            if body is not None and resp_rec.get("body") is not None:
                _pair_ids(resp_rec["body"], body, ids)
            if isinstance(body, dict) and str(body.get("ref", "")).startswith("/pipelines/"):
                eid = body["ref"].rsplit("/", 1)[-1]
                executions.append(eid)
                if not name.startswith("58-"):
                    h.finish(eid)
            if name.startswith("59-"):
                h.finish(executions[-1])
            if ex.get("note") == "save pipeline config" and resp.status_code == 200:
                # the capture waited until the saved config was readable
                app_, pname = req["body"]["application"], req["body"]["name"]
                h.wait(lambda app_=app_, pname=pname: h.gate.get(
                    f"/applications/{app_}/pipelineConfigs/{pname}").status_code == 200,
                       "visible")
            if name.startswith("10-") and body:
                tid = body["ref"].rsplit("/", 1)[-1]
                h.wait(lambda tid=tid: h.gate.get(f"/tasks/{tid}").json()["status"] ==
                       "SUCCEEDED", "application task")
            if name in GATE_WAIVED:
                RESULTS.setdefault("gate-api", []).append((name, 0, 0, 1))
                continue
            if name in GATE_BODY_SHAPE_ONLY:
                rec_list = resp_rec["body"] if isinstance(resp_rec["body"], list) \
                    else [resp_rec["body"]]
                act_list = body if isinstance(body, list) else [body]
                want = [(e["status"], stage_statuses(e)) for e in rec_list]
                got = [(e["status"], stage_statuses(e)) for e in act_list]
                ok = len(want) == len(got) and all(
                    w[0] == g[0] and w[1]["deployB"] == g[1]["deployB"]
                    and w[1]["webhook"] == g[1]["webhook"] for w, g in zip(want, got,
                                                                           strict=True))
                if not ok:
                    results.append((name, f"executions {got} != {want}"))
                RESULTS.setdefault("gate-api", []).append((name, len(want), len(want), 1))
                continue
            c = compare(resp_rec.get("body"), body, waivers=GATE_BODY_WAIVERS)
            RESULTS.setdefault("gate-api", []).append((name, c.matched, c.leaves,
                                                       len(c.waived)))
            if c.diffs:
                results.append((name, explain(c, 8)))
    assert not results, "\n".join(f"{n}: {r}" for n, r in results)


GATE_BODY_WAIVERS = [
    (r"\.variables\[\d+\]\.value$|\.context\.pipelineTemplate$",
     "base64 of the template as Orca serialized it (compared decoded in test_gate_units)"),
    (r"\.(stackTrace|responseBody)$", "Java stack trace / Front50 body text with a timestamp"),
    (r"^\$\.body$", "relayed downstream body (JSON text with a timestamp)"),
    (r"\.execution\.(stages\[\d+\]\.)?(startTime|endTime)", "timing"),
    (r"\.steps\[\d+\]\.(startTime|endTime)", "timing"),
]


# ------------------------------------------------------------------- Echo examples

EXAMPLE_TYPES = ["orca_pipeline_starting", "orca_stage_starting", "orca_task_starting",
                 "orca_task_complete", "orca_stage_complete", "orca_pipeline_complete"]


def test_echo_examples(h: Harness) -> None:
    """The complete recorded deliveries (one per type and endpoint configuration), field by
    field, from the reference run; failure examples from webhook-404-default (same shapes as
    the recorded webhook-500-default ones, the 404 fails at once)."""
    run = S.reference_run(h)
    by_type: dict[tuple[str, str], Any] = {}
    for r in run.echo:
        ep = r["path"].strip("/").split("/")[1]
        t, *_ = echo_identity(r)
        by_type.setdefault((ep, t.replace(":", "_")), r)
    _compare_examples(by_type, EXAMPLE_TYPES, "reference")


def _compare_examples(by_type: dict[tuple[str, str], Any], types: list[str], src: str) -> None:
    for ep in ("plain", "wrap", "flatten"):
        for t in types:
            ex = fixture(f"echo/examples/{ep}/{t}.json")
            if not ex["source"].startswith(src):
                continue
            rec = ex["request"]
            mine = by_type[(ep, t)]
            assert [k for k, _ in mine["headers"] if k != "Host"] == \
                [k for k, _ in rec["headers"] if k != "Host"]  # h11 writes Host first
            assert dict(mine["headers"])["Content-Type"] == "application/json; charset=UTF-8"
            assert dict(mine["headers"])["User-Agent"] == "okhttp/3.14.9"
            want = json.loads(rec["bodyText"])
            got = json.loads(mine["bodyText"])
            assert list(got) == list(want)
            if ep == "flatten":
                assert isinstance(got["details"], str) and isinstance(got["content"], str)
                want = {k: json.loads(v) if k in ("details", "content") else v
                        for k, v in want.items()}
                got = {k: json.loads(v) if k in ("details", "content") else v
                       for k, v in got.items()}
            c = compare(_sets(want), _sets(got), waivers=ECHO_WAIVERS)
            record("echo examples", f"{ep}/{t}", c)
            assert not c.diffs, (ep, t, explain(c))


ECHO_WAIVERS = [
    (r"\.stackTrace$", "Java stack trace: first line reproduced, frames truncated"),
    (r"\.execution\.stages\[deploy[AB]\]\.(status|startTime|endTime|tasks|context|outputs)",
     "the embedded execution is a snapshot at emission; the parallel deploy stages progress "
     "independently in both systems, so their state at a given event differs"),
    (r"\.execution\.(endTime)$", "pipeline complete: timing"),
    (r"\.webhook\.headers\.(Server|Date|Content-Length)", "local sink"),
]


def _sets(value: Any) -> Any:
    from .conformance import _sort_sets

    return _sort_sets(value)


def test_echo_failure_examples() -> None:
    with running(scale=SCALE) as h:
        run = S.failure_case(h, "webhook-500-default")
    by_type: dict[tuple[str, str], Any] = {}
    for r in run.echo:
        ep = r["path"].strip("/").split("/")[1]
        t, *_ = echo_identity(r)
        by_type.setdefault((ep, t.replace(":", "_")), r)
    _compare_examples(by_type, ["orca_pipeline_failed", "orca_stage_failed",
                                "orca_task_failed"], "failures/webhook-500-default")


def test_echo_receiver_failure() -> None:
    """``retryCount: 3`` -> exactly 3 attempts per event for HTTP 500, then dropped
    (echo/toggle-500-echo-requests.json); the plain endpoints are unaffected."""
    with running(scale=SCALE) as h:
        h.sink.rules["/echo/toggle"] = {"mode": "status", "status": 500}
        pipeline = exchange("echo/02-toggle-500-trigger.json")
        rec = fixture("echo/toggle-500-echo-requests.json")["requests"]
        base = fixture("echo/toggle-500-final.json")
        stages = [{"refId": s["refId"], "requisiteStageRefIds": s["requisiteStageRefIds"],
                   "type": s["type"], "name": s["name"], **s["context"]}
                  for s in base["stages"]]
        cfg = {"application": "refapp", "name": base["name"], "stages": stages}
        h.ensure_app()
        h.save_pipeline(cfg)
        eid = h.trigger("refapp", base["name"], pipeline["request"]["body"])
        h.finish(eid)
        toggle = [r for r in h.sink.requests if r["path"] == "/echo/toggle/"]
        rec_toggle = [r for r in rec if r["path"] == "/echo/toggle/"]
        assert Counter(echo_identity(r)[0] for r in toggle) == Counter(
            echo_identity(r)[0] for r in rec_toggle)
        per_event = Counter(r["bodyJson"]["eventId"] for r in toggle)
        assert set(per_event.values()) == {3}
        deliveries = h.gate.get("/__spinnaker/echo", params={"execution": eid}).json()
        dropped = [d for d in deliveries["deliveries"] if d["dropped"]]
        assert len(dropped) == len(per_event)
    RESULTS.setdefault("echo receiver failure", []).append(
        ("toggle-500", len(toggle), len(rec_toggle), 0))


def test_echo_dropped_connection() -> None:
    """A dropped connection fails each attempt; OkHttp's extra connection retries (up to 7
    requests for the first event in toggle-drop) are not reproduced: waived."""
    with running(scale=SCALE) as h:
        h.sink.rules["/echo/toggle"] = {"mode": "drop"}
        h.ensure_app()
        h.save_pipeline({"application": "refapp", "name": "drop", "stages": [
            {"refId": "1", "requisiteStageRefIds": [], "type": "wait", "name": "w",
             "waitTime": 1}]})
        eid = h.trigger("refapp", "drop", {"type": "manual", "user": "x", "parameters": {}})
        h.finish(eid)
        toggle = [r for r in h.sink.requests if r["path"] == "/echo/toggle/"]
        assert len(toggle) == 6 * 3
    RESULTS.setdefault("echo receiver failure", []).append(("toggle-drop", 18, 22, 1))


# ------------------------------------------------------------------- session 2: stages/

STAGE_CASES = [(g, c) for g in (*S.STAGE_GROUPS, "composite") for c in S.stage_cases(g)]


@pytest.mark.parametrize(("group", "case"), STAGE_CASES, ids=[f"{g}/{c}" for g, c in
                                                             STAGE_CASES])
def test_stage_case(group: str, case: str) -> None:
    """Final execution, per-stage status sequence, webhook requests and Echo events of every
    case in ``stages/check-preconditions/`` and ``stages/wait/``."""
    name = f"{group}/{case}"
    if name in WAIVED_SCENARIOS:
        RESULTS.setdefault(f"stages/{group}", []).append((case, 0, 0, 1))
        pytest.skip(WAIVED_SCENARIOS[name])
    with contextlib.ExitStack() as stack:
        h = stack.enter_context(running(scale=SCALE))
        seed_before_objects(h, group, case)
        git = None
        if group in ("bake-manifest", "composite"):
            git = bake_setup(h, stack, case, group)
        run = S.stage_case(h, group, case, git=git)
        states = h.states[run.actual["id"]]
        responses = dict(S.INTERACTION_RESPONSES)
        deployer = h.emu.deployer
        ledger = {(r.account, r.namespace, r.kind, r.name)
                  for r in h.emu.store.applied_records()}
        child = None
        if group in ("pipeline", "composite"):
            cid = next(s for s in run.actual["stages"]
                       if s["type"] == "pipeline")["context"].get("executionId")
            child = h.finish(cid) if cid else None
            child_states = h.states.get(cid, [])
            all_echo = [r for r in h.sink.requests if r["path"].startswith("/echo/")]
            listing = h.gate.get("/applications/refapp/pipelines",
                                 params={"limit": 2, "expand": "false"}).json()
    c = compare_execution(run.recorded, run.actual, name)
    record(f"stages/{group}", case, c)
    assert not c.diffs, explain(c)
    assert stage_statuses(run.actual) == stage_statuses(run.recorded)
    assert [s["refId"] for s in run.actual["stages"]] == \
        [s["refId"] for s in run.recorded["stages"]]
    check_polling(states, recorded_states(f"stages/{group}/{case}/run-polling.json"))
    if any(r["path"].startswith("/hook") for r in run.recorded_webhooks):
        check_webhooks(run)
    if group in ("pipeline", "composite"):  # the sink saw both executions' events
        check_echo_of(run, run.actual["id"], run.recorded["id"])
    else:
        check_echo(run, f"stages/{group}")
    check_stage_objects(group, case, deployer, ledger)
    if group == "pipeline":
        check_child(case, run, child, child_states, listing, all_echo)
    if group == "composite" and child is not None:
        assert child["status"] == "SUCCEEDED" and child["trigger"]["type"] == "pipeline"
    for fname, resp in responses.items():
        rec = exchange(f"stages/{group}/{case}/{fname}")["response"]
        assert resp.status_code == rec["status"], (fname, resp.text)
        assert resp.headers.get("content-type") == dict(rec["headers"]).get("content-type")
        if rec.get("body") is None:
            assert not resp.content
            continue
        c = compare(rec["body"], resp.json(), waivers=STAGE_EXCHANGE_WAIVERS)
        record("gate-api (stages/)", f"{case}/{fname}", c)
        assert not c.diffs, explain(c)


def seed_before_objects(h: Harness, group: str, case: str) -> None:
    """The capture namespaces were not always empty (``before-objects-<ns>.yaml``: objects of
    an earlier case, e.g. the Deployment patched by patch-manifest/strategies): the
    recording deployer starts with them, in both accounts (one cluster in the capture)."""
    deployer = h.emu.deployer
    if not isinstance(deployer, RecordingDeployer):
        return
    for path in sorted((FIX / "stages" / group / case).glob("before-objects-*.yaml")):
        objs = [o for o in _objects(path).values()]
        for account in ("target-a", "target-b"):
            deployer.seed(account, objs)


def bake_setup(h: Harness, stack: contextlib.ExitStack, case: str,
               group: str = "bake-manifest") -> tuple[str, str, str]:
    """The case's kustomize tree in the GHES emulator (git smart HTTP), the capture's
    ``gitea`` git/repo account, and a real kustomize (skipped without one)."""
    from mockyard.spinnaker.config import ArtifactAccount

    from .ghes_helper import ghes_repo

    if shutil.which("git") is None or not (shutil.which("kustomize") or shutil.which("kubectl")):
        pytest.skip("git and kustomize (or kubectl kustomize) needed")
    tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    recorded_commit, files = S.repository_files(f"stages/{group}/{case}")
    _, url, sha = stack.enter_context(ghes_repo(tmp, files))
    h.emu.config.accounts.artifacts.append(ArtifactAccount("gitea", "gitrepo"))
    h.emu.config.git_cache = str(tmp / "git-cache")
    return recorded_commit, url, sha


def check_child(case: str, run: S.Run, child: Any, states: list[Any],
                listing: list[Any], echo: list[Any]) -> None:
    """stages/pipeline: the child execution (final JSON, polling, Echo events) and the
    execution listing (parent and child, ``expand=false``)."""
    base = f"stages/pipeline/{case}"
    rec = fixture(f"{base}/child-final.json")
    c = compare_execution(rec, child, f"pipeline/{case}/child")
    record("stages/pipeline (child)", case, c)
    assert not c.diffs, explain(c)
    assert stage_statuses(child) == stage_statuses(rec)
    check_polling(states, recorded_states(f"{base}/child-polling.json"))
    child_run = S.Run(f"pipeline/{case}/child", rec, child, [], [], echo,
                      [r for r in fixture(f"{base}/child-echo-events.json")["requests"]])
    check_echo_of(child_run, child["id"], rec["id"])
    names = [(e["name"], e["status"], e["trigger"]["type"]) for e in listing]
    assert (run.actual["name"], run.actual["status"], "manual") in names
    assert (child["name"], child["status"], "pipeline") in names


def check_echo_of(run: S.Run, mine: str, recorded: str) -> None:
    """Echo events of one execution among those of several (parent and child)."""
    def of(reqs: list[Any], eid: str) -> list[Any]:
        out = []
        for r in reqs:
            body = r.get("bodyJson")
            if not body:
                continue
            content = body.get("content") or {}
            if not isinstance(content, dict):
                continue
            ex = content.get("execution") or {}
            if content.get("executionId", ex.get("id")) == eid:
                out.append(r)
        return out

    run.echo = of(run.echo, mine)
    run.recorded_echo = of(run.recorded_echo, recorded)
    check_echo(run, run.name)


ACCOUNT_OF_NS = {"golden-legacy-b": "target-b", "golden-pre-t-b": "target-b"}
"""Namespaces the capture deployed through target-b (one cluster, two accounts)."""

OBJECTS_WAIVED: dict[str, str] = {}


def _objects(path: Any) -> dict[tuple[str, str], Any]:
    out = {}
    for doc in yaml.safe_load_all(path.read_text()):
        for obj in (doc or {}).get("items", [doc] if doc else []):
            if obj["kind"] in ("ReplicaSet", "Pod") or obj["metadata"]["name"] == \
                    "kube-root-ca.crt":
                continue  # controllers' and the cluster's objects
            out[(obj["kind"], obj["metadata"]["name"])] = obj
    return out


def check_stage_objects(group: str, case: str, deployer: Any, ledger: set[Any]) -> None:
    """The objects in the recorded namespaces after the run (``run-objects-<ns>.yaml``):
    every object the run created exists with the recorded labels and annotations
    (``kubernetes.io/change-cause`` included), the emulator holds nothing the recording
    lacks (deleted objects are gone), and its ledger lists exactly its objects. Objects that
    pre-existed in the capture namespace (``before-objects-<ns>.yaml``) are not expected."""
    if f"{group}/{case}" in OBJECTS_WAIVED or not isinstance(deployer, RecordingDeployer):
        return
    base = FIX / "stages" / group / case
    for path in sorted(base.glob("run-objects-*.yaml")):
        ns = path.name.removeprefix("run-objects-").removesuffix(".yaml")
        recorded = _objects(path)
        before_path = base / f"before-objects-{ns}.yaml"
        before = _objects(before_path) if before_path.exists() else {}
        mine = {(k, n): o for (k, o_ns, n), o in deployer.objects.get(
            ACCOUNT_OF_NS.get(ns, "target-a"), {}).items() if o_ns == ns and k != "Pod"}
        assert set(mine) <= set(recorded), (sorted(set(mine) - set(recorded)), path.name)
        for key, obj in recorded.items():
            if key not in mine:
                assert key in before, (key, path.name)
                continue
            md, got = obj["metadata"], mine[key]["metadata"]
            want = {"labels": md.get("labels"), "annotations": {
                k: v for k, v in (md.get("annotations") or {}).items()
                if k != "deployment.kubernetes.io/revision"}}
            c = compare(want, {"labels": got.get("labels"), "annotations": {
                k: v for k, v in (got.get("annotations") or {}).items()
                if k != "deployment.kubernetes.io/revision"} or None})
            record("applied objects", f"stages/{group}/{case} {key[0]}/{key[1]}", c)
            assert not c.diffs, explain(c)
        own = {(k, n) for (_, rns, k, n) in ledger if rns == ns and k != "Pod"}
        assert own <= set(mine), (sorted(own - set(mine)), path.name)
        assert {key for key in recorded if key not in before} <= own, path.name


STAGE_EXCHANGE_WAIVERS: list[tuple[str, str]] = []
"""Gate exchanges of the stages/ cases (03/04 of skip-remaining-wait and of the
manual-judgment cases): none needed."""


WAIVED_SCENARIOS = {
    "bake-manifest/overlay-first-bake-timeout": "capture artefact: kustomize under QEMU took "
    "21-37 s, beyond Orca's 20 s read timeout to Rosco; the emulator bakes the overlay "
    "(test_bake_overlay_with_patch, which also checks the timeout path when the bake time is "
    "configured above the read timeout)",
    "check-preconditions/cluster-size": "clusterSize preconditions need Clouddriver's cluster "
    "and server-group model; the compatibility report refuses them "
    "(test_units::test_check_cluster_size_unsupported)",
}


@pytest.mark.parametrize("case", ["success", "mid-pipeline-failure"])
def test_composite_preconditions(case: str) -> None:
    """stages/composite: its checkPreconditions stage (two expression preconditions, one
    built from a template variable) and its wait stage replayed on their own, stage by stage
    (the whole template is replayed by test_stage_case[composite/...])."""
    with running(scale=SCALE) as h:
        run = S.composite_isolated(h, case)
    rec = {s["refId"]: s for s in run.recorded["stages"]}
    act = {s["refId"]: s for s in run.actual["stages"]}
    assert set(act) == {"check<1", "check<2", "check", "wait"}
    for ref in sorted(act):
        if ref == "wait" and rec[ref]["status"] == "NOT_STARTED":
            continue  # mid-pipeline-failure stopped at the webhook before the wait
        c = compare(rec[ref], act[ref], waivers=[
            (r"^\$\.requisiteStageRefIds", "re-attached to the check stage (the stages "
             "between are not replayed)")])
        record("stages/composite (isolated)", f"{case} {ref}", c)
        assert not c.diffs, explain(c)


# ------------------------------------------------------------------- report


def test_report() -> None:
    """Prints the per-group conformance counts (run last; ``-s`` or ``-rA`` shows them)."""
    lines = []
    for group, rows in sorted(RESULTS.items()):
        matched = sum(r[1] for r in rows)
        leaves = sum(r[2] for r in rows)
        waived = sum(r[3] for r in rows)
        lines.append(f"{group:32} {len(rows):3} comparisons  {matched}/{leaves} leaves  "
                     f"{waived} waived")
    print("\n".join(lines))


def _unused() -> Any:  # keep imports referenced for type checkers
    return COMPLETED, unquote_plus
