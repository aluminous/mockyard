"""Unit tests for the pipeline features of golden capture 3 that the replays do not reach:
artifact replacement per kind, required artifacts, the runJobManifest alias, property files,
artifact accounts (artifacts.yaml, the GHES default), the templated limitConcurrent default,
and the three toy tools' pipelines in ``spinnaker check``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker.artifacts import (
    ArtifactResolutionError,
    artifact_matches,
    resolve_expected_artifacts,
)
from mockyard_emulators.spinnaker.compat import check_document
from mockyard_emulators.spinnaker.config import SpinnakerConfig
from mockyard_emulators.spinnaker.expressions import Expressions
from mockyard_emulators.spinnaker.manifests import docker_name, replace_artifacts, unbound_required
from mockyard_emulators.spinnaker.stages import builtin_registry
from mockyard_emulators.spinnaker.stages.run_job import job_state, parse_properties
from mockyard_emulators.spinnaker.templates import plan

from .harness import Harness, running
from .test_units import run_plain

TOY = Path(__file__).parent / "inputs" / "toy"
IMAGE = {"type": "docker/image", "name": "registry.example.com/app",
         "reference": "registry.example.com/app:1.2.3"}


def workload(kind: str, image: str = "registry.example.com/app:old") -> dict[str, Any]:
    pod = {"containers": [{"name": "c", "image": image}],
           "initContainers": [{"name": "i", "image": image}]}
    spec: dict[str, Any] = {"template": {"spec": pod}}
    if kind == "CronJob":
        spec = {"jobTemplate": {"spec": {"template": {"spec": pod}}}}
    if kind == "Pod":
        spec = pod
    api = "argoproj.io/v1alpha1" if kind == "Rollout" else "apps/v1"
    return {"apiVersion": api, "kind": kind, "metadata": {"name": "x"}, "spec": spec}


@pytest.mark.parametrize("kind", ["Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job",
                                  "CronJob"])
def test_docker_image_is_swapped_into_known_workloads(kind: str) -> None:
    out, bound = replace_artifacts(workload(kind), [IMAGE], "ns", "acct")
    text = json.dumps(out)
    assert "registry.example.com/app:1.2.3" in text and ":old" not in text
    assert bound == [IMAGE]


def test_pod_replaces_only_its_containers_by_exact_name() -> None:
    """``Replacer.podDockerImage`` has no nameFromReference: the image must equal the
    artifact's name (a tagged image is not swapped)."""
    out, bound = replace_artifacts(workload("Pod"), [IMAGE], "ns", "acct")
    assert bound == [] and out == workload("Pod")
    out, bound = replace_artifacts(workload("Pod", "registry.example.com/app"), [IMAGE], "ns",
                                   "acct")
    assert out["spec"]["containers"][0]["image"] == IMAGE["reference"]
    assert out["spec"]["initContainers"][0]["image"] == "registry.example.com/app"
    assert bound == [IMAGE]


def test_rollout_is_never_swapped_and_a_required_image_then_fails() -> None:
    """Clouddriver 7.3.3: a Rollout is an unregistered custom resource, no replacers."""
    out, bound = replace_artifacts(workload("Rollout"), [IMAGE], "ns", "acct")
    assert out == workload("Rollout") and bound == []
    message = unbound_required([IMAGE], bound)
    assert message is not None and message.startswith(
        "The following required artifacts could not be bound: '[ArtifactKey(type=docker/image, "
        "name=registry.example.com/app, version=null, location=null, reference=registry."
        "example.com/app:1.2.3)]'.")


def test_docker_name_from_reference() -> None:
    assert docker_name("a/b:1") == "a/b"
    assert docker_name("a/b@sha256:abc") == "a/b"
    assert docker_name("host:5000/b") == "host"  # Clouddriver's own quirk (a port)


def test_kubernetes_artifacts_only_in_their_namespace_and_account() -> None:
    dep = workload("Deployment")
    dep["spec"]["template"]["spec"]["volumes"] = [{"name": "v", "configMap": {"name": "cfg"}}]
    cm = {"type": "kubernetes/configMap", "name": "cfg", "reference": "cfg-v001",
          "location": "ns", "metadata": {"account": "acct"}}
    out, _ = replace_artifacts(dep, [cm], "ns", "acct")
    assert out["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"] == "cfg-v001"
    for ns, acct in (("other", "acct"), ("ns", "other")):
        out, bound = replace_artifacts(dep, [cm], ns, acct)
        assert bound == []


def test_expected_artifact_matching_and_errors() -> None:
    assert artifact_matches({"type": "docker/image", "name": "a/.*"},
                            {"type": "docker/image", "name": "a/b"})
    assert not artifact_matches({"name": "a"}, {"name": "ab"})  # whole value
    assert artifact_matches({}, {"type": "x"})
    two = [{"type": "docker/image", "name": "a"}, {"type": "docker/image", "name": "a",
                                                   "version": "2"}]
    with pytest.raises(ArtifactResolutionError, match="matches multiple artifacts"):
        resolve_expected_artifacts([{"id": "e", "matchArtifact": {"name": "a"}}], two,
                                   lambda: [])
    arts, bound = resolve_expected_artifacts(
        [{"id": "e", "matchArtifact": {"name": "z"}, "usePriorArtifact": True}], [],
        lambda: [{"type": "t", "name": "z"}])
    assert bound[0]["boundArtifact"]["name"] == "z" and arts[0]["name"] == "z"


def test_property_file_parsing() -> None:
    log = ("noise\nSPINNAKER_PROPERTY_RELEASE=r-1\n  SPINNAKER_PROPERTY_A=b=c\n"
           'SPINNAKER_CONFIG_JSON={"nested": {"a": 1}}\n')
    assert parse_properties(log) == {"release": "r-1", "nested": {"a": 1}}


def test_job_state() -> None:
    assert job_state({"spec": {}}) == "Running"
    assert job_state({"spec": {"completions": 2}, "status": {"succeeded": 1}}) == "Running"
    assert job_state({"spec": {}, "status": {"succeeded": 1}}) == "Succeeded"
    assert job_state({"spec": {}, "status": {"conditions": [
        {"type": "Failed", "status": "True"}]}}) == "Failed"


@pytest.fixture
def h() -> Any:
    with running(scale=0.01) as harness:
        yield harness


def test_run_job_manifest_without_alias_fails_like_orca(h: Harness) -> None:
    job = {"apiVersion": "batch/v1", "kind": "Job",
           "metadata": {"name": "j", "namespace": "default"},
           "spec": {"template": {"spec": {"containers": [{"name": "c", "image": "x"}]}}}}
    ex = run_plain(h, "no-alias", [{"refId": "1", "requisiteStageRefIds": [],
                                    "type": "runJobManifest", "name": "Job",
                                    "account": "target-a", "cloudProvider": "kubernetes",
                                    "source": "text", "manifest": job}])
    stage = ex["stages"][0]
    assert ex["status"] == "TERMINAL" and stage["status"] == "TERMINAL"
    assert stage["tasks"] == [] and stage["context"]["beforeStagePlanningFailed"] is True
    assert stage["context"]["exception"]["details"]["errors"][0].startswith(
        "No StageDefinitionBuilder implementation for runJobManifest(alias: null) found")


def test_required_image_bound_from_trigger_artifacts(h: Harness) -> None:
    dep = workload("Deployment")
    dep["metadata"]["namespace"] = "default"
    dep["spec"]["selector"] = {"matchLabels": {"a": "b"}}
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "bind", "stages": [
        {"refId": "1", "requisiteStageRefIds": [], "type": "deployManifest", "name": "D",
         "account": "target-a", "cloudProvider": "kubernetes", "source": "text",
         "manifests": [dep], "requiredArtifactIds": ["img"]}],
        "expectedArtifacts": [{"id": "img", "matchArtifact": {
            "type": "docker/image", "name": "registry.example.com/app"}}]})
    eid = h.trigger("refapp", "bind", {"type": "manual", "user": "u", "artifacts": [IMAGE]})
    ex = h.finish(eid)
    assert ex["status"] == "SUCCEEDED", ex["stages"][0]["context"].get("exception")
    live = h.emu.deployer.objects["target-a"][("Deployment", "default", "x")]
    assert live["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE["reference"]


def test_webhook_matches_the_templates_expected_artifacts(h: Harness) -> None:
    """The template's trigger names the template's expected artifact, bound from the payload."""
    h.ensure_app()
    h.save_template({"id": "art", "schema": "v2", "metadata": {
        "name": "art", "description": "d", "owner": "o", "scopes": ["global"]},
        "protect": False, "variables": [{"name": "image", "type": "string"}],
        "pipeline": {"stages": [], "triggers": [
            {"type": "webhook", "enabled": True, "source": "art-hook",
             "expectedArtifactIds": ["img"]}],
            "expectedArtifacts": [{"id": "img", "matchArtifact": {
                "type": "docker/image", "name": "${templateVariables.image}"}}]}})
    h.save_pipeline({"application": "refapp", "name": "tpl", "schema": "v2",
                     "type": "templatedPipeline", "variables": {"image": "app"},
                     "template": {"reference": "spinnaker://art", "artifactAccount":
                                  "front50ArtifactCredentials",
                                  "type": "front50/pipelineTemplate"}})
    before = set(h.emu.store.executions)
    for name in ("other", "app"):  # the first matches nothing, so it starts nothing
        h.gate.post("/webhooks/webhook/art-hook", json={"artifacts": [
            {"type": "docker/image", "name": name, "reference": f"{name}:hook"}]})
    [fired] = h.wait(lambda: set(h.emu.store.executions) - before, "the webhook's execution")
    trigger = h.finish(fired)["trigger"]
    assert trigger["resolvedExpectedArtifacts"][0]["boundArtifact"]["reference"] == "app:hook"


def test_a_direct_trigger_of_type_webhook_is_not_echos(h: Harness) -> None:
    """The route decides, not what the body calls itself: Orca plans the saved config of a
    direct trigger, so the execution lists no template ``source``."""
    h.ensure_app()
    h.save_template({"id": "direct", "schema": "v2", "metadata": {
        "name": "direct", "description": "d", "owner": "o", "scopes": ["global"]},
        "protect": False, "variables": [], "pipeline": {"stages": [], "triggers": [
            {"type": "webhook", "enabled": True, "source": "direct-hook"}]}})
    h.save_pipeline({"application": "refapp", "name": "direct-tpl", "schema": "v2",
                     "type": "templatedPipeline", "variables": {},
                     "template": {"reference": "spinnaker://direct", "artifactAccount":
                                  "front50ArtifactCredentials",
                                  "type": "front50/pipelineTemplate"}})
    direct = h.finish(h.trigger("refapp", "direct-tpl", {"type": "webhook"}))
    assert direct["trigger"]["type"] == "webhook" and "source" not in direct
    before = set(h.emu.store.executions)
    h.gate.post("/webhooks/webhook/direct-hook", json={})
    [fired] = h.wait(lambda: set(h.emu.store.executions) - before, "the webhook's execution")
    assert h.finish(fired)["source"]["type"] == "templatedPipeline"


def test_templated_limit_concurrent_default() -> None:
    template = {"id": "t", "schema": "v2", "variables": [], "pipeline": {"stages": []}}
    cfg = {"application": "a", "name": "n", "template": {"reference": "spinnaker://t"}}
    assert plan(template, cfg, Expressions()).pipeline["limitConcurrent"] is True
    assert plan(template, cfg, Expressions()).pipeline["keepWaitingPipelines"] is False
    assert plan(template, {**cfg, "limitConcurrent": False}, Expressions()).pipeline[
        "limitConcurrent"] is False
    tpl = {**template, "pipeline": {"stages": [], "limitConcurrent": True}}
    assert plan(tpl, {**cfg, "limitConcurrent": False}, Expressions()).pipeline[
        "limitConcurrent"] is True  # the template's value wins (V2SchemaExecutionGenerator)


def test_artifact_accounts_home_and_ghes_default(tmp_path: Path) -> None:
    root = tmp_path / "spinnaker"
    root.mkdir()
    (tmp_path / "ghes.yaml").write_text("users:\n  - login: alice\n    tokens: [ghp_a]\n")
    (root / "accounts.yaml").write_text("# generated\naccounts: [{name: k8s}]\n")
    (root / "artifacts.yaml").write_text(
        "artifacts:\n  github: [{name: ghe-shipit, useContentAPI: true}]\n"
        "  gitrepo: [{name: ghe-git}]\n")
    cfg = SpinnakerConfig.load(tmp_path)
    accounts = {a.name: a for a in cfg.accounts.artifacts}
    assert accounts["ghes"].type == "github" and accounts["ghes"].token == "ghp_a"
    assert accounts["ghes-git"].type == "gitrepo"
    assert accounts["ghe-shipit"].use_content_api and accounts["ghe-git"].type == "gitrepo"
    (root / "artifacts.yaml").write_text("artifacts: {bogus: []}\n")
    with pytest.raises(ValueError, match="bogus"):
        SpinnakerConfig.load(tmp_path)


# ------------------------------------------------------------------- toy pipelines

TOY_EXPECTED = {
    "promoter-deploy-prod-eu-west.json": (True, []),
    "promoter-deploy-prod-us-east.json": (True, []),
    "promoter-deploy-staging.json": (True, []),
    "shipit-deploy-production.json": (True, []),
    "shipit-deploy-staging.json": (True, []),
    "shipwatch-example-app-release.json": (True, []),
    # runJobManifest without alias: runJob fails in real Orca 2.19.0 too
    "shipwatch-deploy.json": (True, ["Wait for rollout (staging)", "Wait for rollout (prod)"]),
}


@pytest.mark.parametrize("name", sorted(TOY_EXPECTED))
def test_toy_tool_pipelines(name: str) -> None:
    doc = json.loads((TOY / name).read_text())
    report = check_document(doc, builtin_registry(), Expressions())
    supported, failing = TOY_EXPECTED[name]
    assert report.supported is supported, report.text()
    assert [f.split("'")[1] for f in report.failures] == failing, report.text()


def _deploy(**kw: Any) -> dict[str, Any]:
    return {"refId": "1", "requisiteStageRefIds": [], "type": "deployManifest", "name": "D",
            "account": "target-a", "cloudProvider": "kubernetes", "source": "artifact", **kw}


def test_check_reports_references_that_fail_at_runtime(tmp_path: Path) -> None:
    """shipit F2, relcut gap 8, shipwatch 5: a pipeline naming an artifact account that is not
    configured, or an expected artifact nothing declares, is not "supported"."""
    root = tmp_path / "spinnaker"
    root.mkdir()
    (root / "artifacts.yaml").write_text("artifacts:\n  github: [{name: ghe-shipit}]\n")
    accounts = SpinnakerConfig.load(tmp_path).accounts
    manifest = {"id": "m", "matchArtifact": {"type": "github/file", "name": "a.yaml"},
                "useDefaultArtifact": True,
                "defaultArtifact": {"type": "github/file", "artifactAccount": "nope"}}
    trigger_only = {"id": "n", "matchArtifact": {"type": "github/file", "name": "b.yaml"}}
    doc = {"application": "app", "name": "p", "expectedArtifacts": [manifest, trigger_only],
           "stages": [
        _deploy(manifestArtifactId="m", manifestArtifactAccount="ghe-other"),
        _deploy(refId="2", name="E", manifestArtifactId="dangling",
                requiredArtifactIds=["gone"], manifestArtifactAccount="ghe-shipit"),
        _deploy(refId="3", name="F", manifestArtifactId="n"),
        {"refId": "4", "requisiteStageRefIds": [], "type": "bakeManifest", "name": "B",
         "templateRenderer": "KUSTOMIZE", "kustomizeFilePath": "k/kustomization.yaml",
         "outputName": "o", "inputArtifact": {"id": "repo", "account": "ghe-git"}}]}
    report = check_document(doc, builtin_registry(), Expressions(), accounts=accounts)
    text = report.text()
    assert report.supported and len(report.failures) == 4, text
    assert text.splitlines()[0] == "pipeline p: runs, but WILL FAIL (4 below)"
    assert ("WILL FAIL (with this configuration): stage 'D' (deployManifest): artifact "
            "account 'ghe-other' is not configured") in text
    assert "No artifact account found" in text
    assert "manifestArtifactId 'dangling' names no expected artifact" in text
    assert "requiredArtifactIds 'gone'" in text and "inputArtifact.id 'repo'" in text
    assert "No manifest artifact account was specified." in text  # stage F, a warning
    assert "'ghe-git' is not configured" in text and "account 'nope'" in text
    assert report.to_json()["ok"] is False
    # without a config folder the accounts are not checked; declared ids are fine
    doc["stages"] = doc["stages"][:1]
    report = check_document(doc, builtin_registry(), Expressions())
    assert report.failures == [] and report.text().startswith("pipeline p: supported")


def test_bake_settings_and_hosts_follow_a_config_reload(tmp_path: Path) -> None:
    """shipwatch 10: ``bake.git_cache`` (and ``bake.kustomize``) needed a restart while
    ``artifacts.yaml`` was live; now both follow a reload."""
    import asyncio

    from mockyard_emulators.core.app import ControlRuntime
    from mockyard_emulators.spinnaker.app import SpinnakerEmulator

    root = tmp_path / "spinnaker"
    root.mkdir()
    emu = SpinnakerEmulator(ControlRuntime.create().sink("spinnaker"), config_dir=tmp_path)

    async def scenario() -> None:
        await emu.start()
        try:
            first = emu.services.git_repos
            emu.services.kustomize  # noqa: B018 - made from the first config
            (root / "spinnaker.yaml").write_text(
                f"bake: {{git_cache: {tmp_path / 'cache'}, kustomize: /opt/kustomize}}\n")
            (root / "artifacts.yaml").write_text("hosts: {ghe.example.com: ghes}\n")
            status = await emu.reconcile()
            assert status["sections"]["spinnaker"]["status"] == "applied", status
            assert emu.services.git_repos is not first
            assert emu.services.git_repos.root == tmp_path / "cache"
            assert emu.services.kustomize.command[0] == "/opt/kustomize"
            assert emu.config.accounts.hosts == {"ghe.example.com": "ghes"}
        finally:
            await emu.stop()

    asyncio.run(scenario())
