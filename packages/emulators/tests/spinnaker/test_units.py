"""Unit tests: planning, graph semantics, stages, manifests, Echo, compatibility, plugins,
reset with the ledger, config, CLI and the ``yard.spinnaker`` facade."""

from __future__ import annotations

import asyncio
import base64
import json
import random
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx
import pytest
import yaml

from mockyard_emulators.spinnaker.compat import check_document
from mockyard_emulators.spinnaker.config import (
    ConfigError,
    EchoConfig,
    EchoEndpoint,
    SpinnakerConfig,
)
from mockyard_emulators.spinnaker.deployer import RecordingDeployer, last_applied
from mockyard_emulators.spinnaker.echo import EchoEvent, EchoPublisher
from mockyard_emulators.spinnaker.expressions import Expressions
from mockyard_emulators.spinnaker.manifests import (
    deploy_order,
    java_list_sort,
    prepare,
    referenced_names,
    spinnaker_kind,
)
from mockyard_emulators.spinnaker.model import java_hash_order, jmap, ulid
from mockyard_emulators.spinnaker.stages import builtin_registry
from mockyard_emulators.spinnaker.stages.webhook import duration_words, status_name
from mockyard_emulators.spinnaker.templates import (
    PlanError,
    plan,
    template_variables,
    validate_template,
)
from mockyard_emulators.spinnaker.timing import Timing

from .harness import FIX, Harness, exchange, running

TEMPLATE = exchange("gate-api/14-template-create.json")["request"]["body"]


def wait_stage(ref: str, name: str, after: list[str] | None = None, **kw: Any) -> dict[str, Any]:
    return {"refId": ref, "requisiteStageRefIds": after or [], "type": "wait", "name": name,
            "waitTime": kw.pop("waitTime", 1), **kw}


def run_plain(h: Harness, name: str, stages: list[dict[str, Any]],
              params: dict[str, Any] | None = None, **cfg: Any) -> dict[str, Any]:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": name, "stages": stages, **cfg})
    eid = h.trigger("refapp", name, {"type": "manual", "user": "u",
                                     "parameters": params or {}})
    return h.finish(eid)


def statuses(ex: dict[str, Any]) -> dict[str, str]:
    return {s["refId"]: s["status"] for s in ex["stages"]}


# ------------------------------------------------------------------------ model


def test_java_hash_order_matches_recorded_maps() -> None:
    # reference/run1-final.json: the webhook payload (template keys were sorted)
    keys = ["accounts", "application", "executionId", "manifestRef", "namespace", "release",
            "requester", "triggerUser"]
    assert java_hash_order(keys) == ["requester", "executionId", "manifestRef", "application",
                                     "release", "namespace", "triggerUser", "accounts"]
    assert list(jmap({"b": {"y": 1, "x": 2}, "a": 1})) == java_hash_order(["b", "a"])


def test_ulids_sort_by_time_and_are_unique() -> None:
    ids = [ulid() for _ in range(200)]
    assert len(set(ids)) == 200 and ids == sorted(ids) and all(len(i) == 26 for i in ids)


def test_java_list_sort_calls_comparator_like_timsort() -> None:
    calls: list[tuple[int, int]] = []

    def cmp(a: int, b: int) -> int:
        calls.append((a, b))
        return a - b

    assert java_list_sort([3, 1, 1, 2], cmp) == [1, 1, 2, 3]
    assert calls[0] == (1, 3)  # countRunAndMakeAscending compares a[1] with a[0] first


# ------------------------------------------------------------------- templates


def test_plan_substitutes_template_variables_only() -> None:
    cfg = exchange("gate-api/33-plan.json")["request"]["body"]
    result = plan(TEMPLATE, cfg, Expressions()).pipeline
    stages = {s["refId"]: s for s in result["stages"]}
    assert [s["refId"] for s in result["stages"]] == ["webhook", "deployB", "deployA"]
    assert stages["deployB"]["namespaceOverride"] == "golden-ref-b"
    assert stages["webhook"]["payload"]["release"] == "${ parameters.releaseId }"
    assert stages["webhook"]["notifications"] == []
    assert all(p["inherited"] for p in result["parameterConfig"])
    assert result["templateVariables"]["manifestPath"] == "manifests/rollout.yaml"
    assert result["id"] == "unknown"


def test_plan_missing_variable() -> None:
    cfg = exchange("gate-api/34-plan-missing-variable.json")["request"]["body"]
    with pytest.raises(PlanError) as exc:
        template_variables(TEMPLATE, cfg)
    assert str(exc.value) == "Missing variable values for: manifestRef"


def test_template_name_validation() -> None:
    assert validate_template({"id": "x", "metadata": {"name": "ok name-1"}}) is None
    assert validate_template({"id": "x", "metadata": {"name": "bad: colon"}})
    assert validate_template({"metadata": {}}) == "missing id"


# ------------------------------------------------------------------- manifests


def test_spinnaker_kind_names() -> None:
    assert spinnaker_kind({"apiVersion": "v1", "kind": "ConfigMap"}) == "configMap"
    assert spinnaker_kind({"apiVersion": "apps/v1", "kind": "Deployment"}) == "deployment"
    assert spinnaker_kind({"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout"}) == \
        "Rollout.argoproj.io"


def _cm_manifests(greeting: str) -> list[dict[str, Any]]:
    text = (FIX / "variants/configmap-versioning/run1-initial-manifest.yaml").read_text()
    return [d for d in yaml.safe_load_all(text.replace("hello", greeting)) if d]


def test_versioning_and_reference_rewriting() -> None:
    first = prepare(_cm_manifests("hello"), app="refapp", override=None,
                    default_namespace="default", existing={})
    names = {p.base_name: p.name for p in first}
    assert names["golden-config"] == "golden-config-v000"
    assert names["golden-secret"] == "golden-secret-v000"
    assert names["golden-config-unversioned"] == "golden-config-unversioned"
    web = next(p for p in first if p.manifest["kind"] == "Deployment").manifest
    env = web["spec"]["template"]["spec"]["containers"][0]["env"]
    assert env[0]["valueFrom"]["configMapKeyRef"]["name"] == "golden-config-v000"
    assert env[1]["valueFrom"]["configMapKeyRef"]["name"] == "golden-config-unversioned"
    assert env[2]["valueFrom"]["secretKeyRef"]["name"] == "golden-secret-v000"
    assert ("ConfigMap", "golden-config-v000") in referenced_names(web)
    cm = next(p for p in first if p.base_name == "golden-config").manifest
    assert cm["metadata"]["labels"]["moniker.spinnaker.io/sequence"] == "0"
    existing = {("golden-cm", p.manifest["kind"], p.base_name): [p.manifest] for p in first}
    same = prepare(_cm_manifests("hello"), app="refapp", override=None,
                   default_namespace="default", existing=existing)
    assert {p.name for p in same} == {p.name for p in first}
    changed = prepare(_cm_manifests("bonjour"), app="refapp", override=None,
                      default_namespace="default", existing=existing)
    assert {p.name for p in changed} >= {"golden-config-v001", "golden-secret-v001"}


def test_annotations_and_namespace_override() -> None:
    text = (FIX / "reference/manifest-rollout.yaml").read_text()
    docs = [d for d in yaml.safe_load_all(text) if d]
    out = prepare(docs, app="refapp", override="elsewhere", default_namespace="default",
                  existing={})
    rollout = out[0].manifest
    assert rollout["metadata"]["namespace"] == "elsewhere"
    ann = rollout["metadata"]["annotations"]
    assert ann["artifact.spinnaker.io/location"] == "elsewhere"
    assert ann["moniker.spinnaker.io/cluster"] == "Rollout.argoproj.io golden-app"
    assert rollout["metadata"]["labels"]["app.kubernetes.io/name"] == "golden-app"  # kept
    svc = out[1].manifest
    assert svc["metadata"]["labels"]["app.kubernetes.io/name"] == "refapp"  # added
    assert rollout["spec"]["template"]["metadata"]["annotations"][
        "artifact.spinnaker.io/type"] == "kubernetes/Rollout.argoproj.io"
    log: list[str] = []
    assert [p.kind for p in deploy_order(out, log.append)] == [
        "service", "service", "Rollout.argoproj.io", "VirtualService.networking.istio.io"]
    assert len(log) == 12  # six comparisons (recorded kato history)


def test_recording_deployer_simulates_recorded_errors() -> None:
    import asyncio

    from mockyard_emulators.spinnaker.config import KubeAccount
    from mockyard_emulators.spinnaker.deployer import DeployError

    dep = RecordingDeployer(namespaces={"a": {"ns"}})
    acct = KubeAccount("a")
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c", "namespace": "ns"},
          "data": {"n": 8}}
    with pytest.raises(DeployError, match="cannot unmarshal number"):
        asyncio.run(dep.apply(acct, cm))
    cm["data"] = {"n": "8"}
    cm["metadata"]["namespace"] = "other"
    with pytest.raises(DeployError, match='namespaces "other" not found'):
        asyncio.run(dep.apply(acct, cm))
    cm["metadata"]["namespace"] = "ns"
    live = asyncio.run(dep.apply(acct, cm)).live
    assert live["metadata"]["annotations"][
        "kubectl.kubernetes.io/last-applied-configuration"] == last_applied(cm)


# ------------------------------------------------------------------- webhook text


def test_duration_words_and_status_names() -> None:
    assert duration_words(302) == "5 minutes 2 seconds"
    assert duration_words(301) == "5 minutes 1 second"
    assert duration_words(300) == "5 minutes"
    assert status_name(404) == "NOT_FOUND" and status_name(500) == "INTERNAL_SERVER_ERROR"


# ------------------------------------------------------------------- executor


def test_dag_runs_parallel_branches_and_joins() -> None:
    with running(scale=0.01) as h:
        ex = run_plain(h, "dag", [wait_stage("a", "A"), wait_stage("b", "B"),
                                  wait_stage("c", "C", ["a", "b"])])
        assert ex["status"] == "SUCCEEDED"
        by = {s["refId"]: s for s in ex["stages"]}
        assert by["c"]["startTime"] >= max(by["a"]["endTime"], by["b"]["endTime"])
        # parallel: each branch started before the other ended
        assert by["a"]["startTime"] <= by["b"]["endTime"]
        assert by["b"]["startTime"] <= by["a"]["endTime"]


def test_stage_enabled_false_skips_and_continues() -> None:
    with running(scale=0.01) as h:
        ex = run_plain(h, "skip", [
            wait_stage("1", "maybe", stageEnabled={"type": "expression",
                                                    "expression": "${parameters.on == 'true'}"}),
            wait_stage("2", "after", ["1"])], params={"on": "false"})
        assert statuses(ex) == {"1": "SKIPPED", "2": "SUCCEEDED"}
        assert "startTime" not in ex["stages"][0]


def test_failure_policies(h: Harness) -> None:
    hook = {"type": "webhook", "url": f"{h.sink.url}/hook/status/404/x", "method": "POST",
            "payload": {}, "waitForCompletion": False, "statusUrlResolution": "getMethod"}
    ex = run_plain(h, "cont", [{"refId": "1", "requisiteStageRefIds": [], "name": "hook",
                                **hook, "continuePipeline": True, "failPipeline": False},
                               wait_stage("2", "after", ["1"])])
    assert (ex["status"], statuses(ex)) == ("SUCCEEDED", {"1": "FAILED_CONTINUE",
                                                          "2": "SUCCEEDED"})
    ex = run_plain(h, "halt", [{"refId": "1", "requisiteStageRefIds": [], "name": "hook",
                                **hook, "failPipeline": False},
                               wait_stage("2", "after", ["1"])])
    assert (ex["status"], statuses(ex)) == ("SUCCEEDED", {"1": "STOPPED", "2": "NOT_STARTED"})
    ex = run_plain(h, "default", [{"refId": "1", "requisiteStageRefIds": [], "name": "hook",
                                   **hook}, wait_stage("2", "par", waitTime=30)])
    assert (ex["status"], statuses(ex)) == ("TERMINAL", {"1": "TERMINAL", "2": "CANCELED"})


def test_cancel_running_execution(h: Harness) -> None:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "c", "stages": [
        wait_stage("1", "long", waitTime=600)]})
    h.clock.limit = h.clock.now() + 100  # emulated time stops while the wait (600 s) runs
    eid = h.trigger("refapp", "c", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: h.gate.get(f"/pipelines/{eid}").json()["stages"][0]["status"] == "RUNNING",
           "running")
    assert h.gate.put(f"/pipelines/{eid}/cancel", params={"reason": "why"}).status_code == 200
    h.clock.limit = None
    ex = h.finish(eid)
    assert ex["status"] == "CANCELED" and ex["canceled"] and ex["cancellationReason"] == "why"
    assert ex["stages"][0]["tasks"][0]["status"] == "CANCELED"
    types = [d["type"] for d in h.gate.get("/__spinnaker/echo",
                                           params={"execution": eid}).json()["deliveries"]
             if d["endpoint"].endswith("/echo/plain/")]
    assert types.count("orca:pipeline:failed") == 2  # recorded: at the request and at the end


def test_unsupported_stage_type_fails_fast(h: Harness) -> None:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "mj", "stages": [
        {"refId": "1", "requisiteStageRefIds": [], "type": "runJob", "name": "MJ"}]})
    resp = h.gate.post("/pipelines/refapp/mj", json={"type": "manual"})
    assert resp.status_code == 501
    assert "runJob" in resp.json()["message"]


def test_unsupported_stage_in_conditional_stage_runs(h: Harness) -> None:
    ex = run_plain(h, "cond", [{"refId": "1", "requisiteStageRefIds": [], "type": "runJob",
                                "name": "maybe", "stageEnabled": {
                                    "type": "expression", "expression": "${false}"}},
                               wait_stage("2", "after", ["1"])])
    assert statuses(ex) == {"1": "SKIPPED", "2": "SUCCEEDED"}


# ------------------------------------------------------------------- compat


def test_compatibility_report_lists_unsupported_parts() -> None:
    doc = {"schema": "v2", "id": "t", "metadata": {"name": "t"}, "variables": [],
           "pipeline": {"triggers": [{"type": "git"}], "limitConcurrent": True, "stages": [
               {"refId": "1", "type": "runJob", "name": "Judge"},
               {"refId": "2", "type": "webhook", "name": "Hook", "url": "x",
                "waitForCompletion": True},
               {"refId": "3", "type": "wait", "name": "W", "waitTime": "${T(Foo).bar()}"},
               {"refId": "4", "type": "deployManifest", "name": "D", "source": "text",
                "manifests": [], "trafficManagement": {"enabled": True}},
               {"refId": "5", "type": "evaluateVariables", "name": "ok",
                "variables": [{"key": "a", "value": "${parameters.x}"}]}]}}
    report = check_document(doc, builtin_registry(), Expressions()).to_json()
    assert not report["supported"]
    text = "\n".join(report["unsupported"])
    for needle in ("runJob", "waitForCompletion", "T(Foo)", "trafficManagement"):
        assert needle in text, needle
    # declared triggers and limitConcurrent no longer block: a note for the trigger
    assert "triggers" not in text and "limitConcurrent" not in text
    assert any("never fired" in n for n in report["notes"]), report["notes"]
    ok = [s for s in report["stages"] if s["refId"] == "5"][0]
    assert ok["supported"]


def test_reference_template_is_fully_supported() -> None:
    report = check_document(TEMPLATE, builtin_registry(), Expressions())
    assert report.supported, report.text()


def test_cli_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from mockyard_emulators.__main__ import main

    path = tmp_path / "t.json"
    path.write_text(json.dumps(TEMPLATE))
    assert main(["spinnaker", "check", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["supported"] is True
    bad = dict(TEMPLATE, pipeline={"stages": [{"refId": "1", "type": "bakeManifest",
                                               "name": "b"}]})
    path.write_text(json.dumps(bad))
    assert main(["spinnaker", "check", str(path)]) == 1
    assert "bakeManifest" in capsys.readouterr().out


# ------------------------------------------------------------------- plugins


def test_plugin_stage_and_override(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    plugins = cfg / "spinnaker" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "custom.py").write_text(
        "from mockyard_emulators.spinnaker.plugins import override, stage\n"
        "@stage('runJobManifest')\n"
        "async def run_job(ctx):\n"
        "    await ctx.sleep(1)\n"
        "    return {'outputs': {'jobStatus': 'SUCCEEDED'}, 'context': {'seen': ctx.parameters}}\n"
        "@override(pipeline='p', stage='Replaced')\n"
        "def replaced(ctx):\n"
        "    return {'error': 'nope'}\n")
    with running(scale=0.01, config_dir=cfg) as h:
        ex = run_plain(h, "p", [{"refId": "1", "requisiteStageRefIds": [],
                                 "type": "runJobManifest", "name": "Job"},
                                {"refId": "2", "requisiteStageRefIds": ["1"], "type": "wait",
                                 "name": "Replaced", "waitTime": 100}], params={"x": "1"})
    by = {s["refId"]: s for s in ex["stages"]}
    assert by["1"]["status"] == "SUCCEEDED" and by["1"]["outputs"] == {"jobStatus": "SUCCEEDED"}
    assert by["1"]["context"]["seen"] == {"x": "1"}
    assert by["1"]["tasks"][0]["implementingClass"] == "mockyard.plugin.run_job"
    assert by["2"]["status"] == "TERMINAL"
    assert by["2"]["context"]["exception"]["details"]["errors"] == ["nope"]


# ------------------------------------------------------------------- echo


def test_echo_order_modes_and_shapes() -> None:
    with running(scale=0.01) as h:
        ex = run_plain(h, "e", [wait_stage("1", "w")])
        plain = [r for r in h.sink.requests if r["path"] == "/echo/plain/"]
        types = [r["bodyJson"]["details"]["type"] for r in plain]
        assert types == ["orca:pipeline:starting", "orca:stage:starting", "orca:task:starting",
                         "orca:task:complete", "orca:stage:complete", "orca:pipeline:complete"]
        wrap = [r for r in h.sink.requests if r["path"] == "/echo/wrap/"]
        assert wrap[0]["bodyJson"]["eventName"] == "spinnaker_events"
        flat = [r for r in h.sink.requests if r["path"] == "/echo/flatten/"]
        assert isinstance(flat[0]["bodyJson"]["content"], str)
        assert ex["status"] == "SUCCEEDED"
        entities = h.runtime.store.list("spinnaker/echo")
        assert len(entities) == len([r for r in h.sink.requests if r["path"].startswith("/echo")])
    orders = []
    for seed in (1, 2):
        cfg = SpinnakerConfig()
        with running(cfg, scale=0.01) as h:
            h.emu.config.echo = EchoConfig([EchoEndpoint(f"{h.sink.url}/echo/s")],
                                           order="shuffled", seed=seed)
            h.emu.echo.config = h.emu.config.echo
            h.emu.config.timing.echo_shuffle_window = 5.0
            run_plain(h, "s", [wait_stage("1", "w"), wait_stage("2", "v")])
            orders.append([r["bodyJson"]["eventId"] and r["bodyJson"]["details"]["type"]
                           for r in h.sink.requests if r["path"] == "/echo/s/"])
    assert all(len(o) == 10 for o in orders)
    assert Counter(orders[0]) == Counter(orders[1])
    random.seed(0)


def test_echo_follows_a_redirect_with_method_and_body() -> None:
    got: list[Any] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            if self.path.endswith("/"):  # "<path>/" is what Echo is configured to call
                self.send_response(307)
                self.send_header("location", self.path.rstrip("/"))
            else:
                got.append(json.loads(body)["details"]["type"])
                self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server, \
            running(SpinnakerConfig(), scale=0.01) as h:
        Thread(target=server.serve_forever, daemon=True).start()
        h.emu.config.echo = EchoConfig([EchoEndpoint(
            f"http://127.0.0.1:{server.server_port}/events")])
        h.emu.echo.config = h.emu.config.echo
        run_plain(h, "r", [wait_stage("1", "w")])
        server.shutdown()
    assert len(got) == 6 and got[0] == "orca:pipeline:starting"


def test_echo_failure_drops_after_retry_count() -> None:
    cfg = SpinnakerConfig()
    with running(cfg, scale=0.01) as h:
        h.emu.config.echo = EchoConfig([EchoEndpoint(f"{h.sink.url}/echo/bad", retry_count=2)])
        h.emu.echo.config = h.emu.config.echo
        h.sink.rules["/echo/bad"] = {"mode": "status", "status": 503}
        run_plain(h, "f", [wait_stage("1", "w")])
        deliveries = h.gate.get("/__spinnaker/echo").json()["deliveries"]
    assert len(deliveries) == 12 and sum(d["dropped"] for d in deliveries) == 6


# ------------------------------------------------------------------- reset and ledger


def test_reset_deletes_applied_objects_and_restores_seeds(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    (cfg / "spinnaker" / "templates").mkdir(parents=True)
    (cfg / "spinnaker" / "templates" / "ref.json").write_text(json.dumps(TEMPLATE))
    (cfg / "spinnaker" / "applications.yaml").write_text("applications: [refapp]\n")
    (cfg / "spinnaker" / "accounts.yaml").write_text(
        "deployer: recording\naccounts: [{name: target-a}]\n")
    deployer = RecordingDeployer(namespaces={"target-a": set()})
    with running(scale=0.01, config_dir=cfg, deployer=deployer) as h:
        assert h.gate.get("/applications/refapp").status_code == 200
        assert h.gate.get("/v2/pipelineTemplates/golden-reference").status_code == 200
        manifests = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "mine"}},
                     {"apiVersion": "v1", "kind": "ConfigMap",
                      "metadata": {"name": "c", "namespace": "mine"}, "data": {"a": "b"}}]
        ex = run_plain(h, "d", [{"refId": "1", "requisiteStageRefIds": [],
                                 "type": "deployManifest", "name": "D", "account": "target-a",
                                 "cloudProvider": "kubernetes", "source": "text",
                                 "moniker": {"app": "refapp"}, "manifests": manifests}])
        assert ex["status"] == "SUCCEEDED", ex["stages"][0]["context"].get("kato.tasks")
        ledger = h.gate.get("/__spinnaker/applied").json()["applied"]
        assert {(r["kind"], r["name"]) for r in ledger} == {("Namespace", "mine"),
                                                             ("ConfigMap", "c-v000")}
        assert [r for r in ledger if r["kind"] == "Namespace"][0]["createdNamespace"]
        assert h.runtime.store.get("spinnaker/applied/target-a/mine/ConfigMap/c-v000")
        h.gate.post("/v2/pipelineTemplates/create", json=dict(TEMPLATE, id="extra"))
        h.reset()
        assert ("target-a", "ConfigMap", "mine", "c-v000") in deployer.deleted_log
        assert ("target-a", "Namespace", "", "mine") in deployer.deleted_log
        assert h.gate.get("/__spinnaker/applied").json()["applied"] == []
        assert h.gate.get("/v2/pipelineTemplates/extra").status_code == 404
        assert h.gate.get("/v2/pipelineTemplates/golden-reference").status_code == 200
        assert h.gate.get("/applications/refapp/pipelines").json() == []


def test_reset_keeps_namespaces_it_did_not_create() -> None:
    deployer = RecordingDeployer(namespaces={"target-a": {"keep"}, "target-b": set()})
    with running(scale=0.01, deployer=deployer) as h:
        ex = run_plain(h, "d", [{"refId": "1", "requisiteStageRefIds": [],
                                 "type": "deployManifest", "name": "D", "account": "target-a",
                                 "cloudProvider": "kubernetes", "source": "text",
                                 "moniker": {"app": "refapp"}, "manifests": [
                                     {"apiVersion": "v1", "kind": "Namespace",
                                      "metadata": {"name": "keep"}}]}])
        assert ex["status"] == "SUCCEEDED"
        h.reset()
    assert not any(k == "Namespace" for _, k, _, _ in deployer.deleted_log)


def test_failed_sibling_does_not_interrupt_a_running_deploy_operation() -> None:
    """failures/deploy-namespace-missing: deployB fails, the execution is TERMINAL and deployA
    becomes CANCELED, but A's Clouddriver operation (the kato task) still applies every
    manifest: its recorded kato.tasks list all four created artifacts. Found live in M8, where
    cancelling the operation left target-a with a Rollout but no VirtualService."""

    deployer = RecordingDeployer(namespaces={"target-a": {"ns"}, "target-b": set()})
    cms = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": f"c{i}"},
            "data": {"k": "v"}} for i in range(30)]

    def stage(ref: str, account: str) -> dict[str, Any]:
        return {"refId": ref, "requisiteStageRefIds": [], "type": "deployManifest",
                "name": ref, "account": account, "cloudProvider": "kubernetes",
                "source": "text", "moniker": {"app": "refapp"}, "namespaceOverride": "ns",
                "manifests": [dict(m, metadata=dict(m["metadata"],
                              annotations={"strategy.spinnaker.io/versioned": "false"}))
                              for m in cms]}

    with running(scale=0.02, deployer=deployer) as h:
        ex = run_plain(h, "partial", [stage("deployA", "target-a"), stage("deployB",
                                                                           "target-b")])
        assert ex["status"] == "TERMINAL"
        assert statuses(ex) == {"deployA": "CANCELED", "deployB": "TERMINAL"}, statuses(ex)
        # settled = the Clouddriver job finished too: all 30 applied although deployA was
        # canceled when B failed
        names = sorted(f"c{i}" for i in range(30))
        assert sorted(k[2] for k in deployer.objects["target-a"]) == names
        ledger = h.gate.get("/__spinnaker/applied").json()["applied"]
        assert sorted(r["name"] for r in ledger if r["account"] == "target-a") == names
        assert not deployer.objects.get("target-b")


# ------------------------------------------------------------------- config


def test_config_rejects_unknown_keys(tmp_path: Path) -> None:
    (tmp_path / "spinnaker").mkdir()
    (tmp_path / "spinnaker" / "echo.yaml").write_text("endpoints: [{url: x, wrapp: true}]\n")
    with pytest.raises(ConfigError, match="wrapp"):
        SpinnakerConfig.load(tmp_path)
    (tmp_path / "spinnaker" / "echo.yaml").write_text("order: emitted\n")
    (tmp_path / "spinnaker" / "spinnaker.yaml").write_text("timing: {scale: 0.1, nope: 1}\n")
    with pytest.raises(ValueError, match="nope"):
        SpinnakerConfig.load(tmp_path)


def test_timing_scale() -> None:
    t = Timing(scale=0.5)
    assert t.s(10) == 5 and t.deploy_task("deployManifest") == pytest.approx(0.4)  # emulated


# ------------------------------------------------------------------- Gate odds


def test_unimplemented_endpoint_is_reported(h: Harness) -> None:
    resp = h.gate.get("/projects")
    assert resp.status_code == 501 and resp.json()["mockyard"]["unimplemented"] == 1
    assert h.runtime.store.get("spinnaker/unimplemented/1").state["path"] == "/projects"


def test_template_task_base64_is_sorted_template(h: Harness) -> None:
    task = h.gate.post("/v2/pipelineTemplates/create", json=TEMPLATE).json()
    blob = next(v["value"] for v in task["variables"] if v["key"] == "pipelineTemplate")
    rec = exchange("gate-api/14-template-create.json")["response"]["body"]
    rec_blob = next(v["value"] for v in rec["variables"] if v["key"] == "pipelineTemplate")
    assert json.loads(base64.b64decode(blob)) == json.loads(base64.b64decode(rec_blob))
    assert base64.b64decode(blob) == base64.b64decode(rec_blob)


def test_save_visibility_delay(h: Harness) -> None:
    h.ensure_app()
    timing = h.emu.config.timing
    # stop emulated time just after the save answered (2.5 s), before it is visible (+0.73 s)
    h.clock.limit = h.clock.now() + timing.save_pipeline + timing.save_visibility / 2
    assert h.gate.post("/pipelines", json={"application": "refapp", "name": "v",
                                           "stages": []}).status_code == 200
    absent = h.gate.get("/applications/refapp/pipelineConfigs/v")
    assert absent.status_code == 404
    assert absent.json()["message"] == \
        "Pipeline config (id: v) not found for Application (id: refapp)"
    h.clock.limit = None
    h.wait(lambda: h.gate.get("/applications/refapp/pipelineConfigs/v").status_code == 200,
           "visible")
    assert h.gate.get("/applications/refapp/pipelineConfigs/v").json()["name"] == "v"


@pytest.fixture
def h() -> Any:
    with running(scale=0.01) as harness:
        yield harness


def test_echo_stop_ends_a_worker_cancelled_as_its_answer_completes() -> None:
    """A reset during a delivery hung for good on Python 3.11: `wait_for` swallowed the cancel
    that arrived between the answer and the worker's next step."""
    publisher = EchoPublisher(EchoConfig(), Timing(), None, None, None)  # type: ignore[arg-type]
    publisher._record = lambda *a: None  # type: ignore[method-assign]
    event = EchoEvent("orca:pipeline:starting", "e", {}, None, None)

    async def run() -> bool:
        class Client(httpx.AsyncClient):
            async def send(self, request: httpx.Request, **kw: Any) -> httpx.Response:
                asyncio.get_running_loop().call_soon(worker.cancel)
                return httpx.Response(200)

        async with Client() as client:
            publisher.client_factory = lambda: client
            q: asyncio.Queue[EchoEvent | None] = asyncio.Queue()
            q.put_nowait(event)
            worker = asyncio.create_task(publisher._worker(EchoEndpoint("http://x/"), q))
            done, _ = await asyncio.wait({worker}, timeout=1)
            worker.cancel()  # so the loop can close when it is still running
            return worker in done

    assert asyncio.run(run())


def test_a_template_with_an_illegal_name_is_refused() -> None:
    with running(scale=0.01) as h:
        body = {**TEMPLATE, "id": "bad", "metadata": {**TEMPLATE["metadata"], "name": "a/b"}}
        task = h.gate.post("/v2/pipelineTemplates/create", json=body).json()
        assert task["status"] == "TERMINAL"
        assert "Illegal template name: a/b" in json.dumps(task)
        assert h.gate.get("/v2/pipelineTemplates/bad").status_code == 404


def test_a_manifest_artifact_nothing_bound_fails_the_deploy() -> None:
    """Orca ``ManifestEvaluator``: no artifact, or one without any account."""
    stage = {"refId": "1", "requisiteStageRefIds": [], "type": "deployManifest", "name": "D",
             "account": "target-a", "cloudProvider": "kubernetes", "source": "artifact",
             "moniker": {"app": "refapp"}, "manifestArtifactId": "m"}
    default = {"type": "http/file", "name": "a.yaml", "reference": "http://127.0.0.1:1/a.yaml"}
    declared = {"id": "m", "matchArtifact": {"type": "http/file", "name": "a.yaml"},
                "useDefaultArtifact": True, "defaultArtifact": default}
    cfg = SpinnakerConfig(strict=False)
    with running(cfg, scale=0.01) as h:
        for name, expected, message in (
                ("none", [], "No manifest artifact was specified."),
                ("account", [declared], "No manifest artifact account was specified.")):
            ex = run_plain(h, name, [stage], expectedArtifacts=expected)
            assert statuses(ex) == {"1": "TERMINAL"}
            assert message in json.dumps(ex["stages"][0]["context"]["exception"])
