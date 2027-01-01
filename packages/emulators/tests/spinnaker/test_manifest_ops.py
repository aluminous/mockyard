"""Unit tests for patchManifest/deleteManifest/findArtifactsFromResource: patch semantics,
selectors, artifact discovery, the Deployer operations (both deployers) and the ledger."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker.config import KubeAccount
from mockyard_emulators.spinnaker.deployer import DeployError, KubectlDeployer, RecordingDeployer
from mockyard_emulators.spinnaker.patching import (
    PatchError,
    json_patch,
    merge_patch,
    strategic_patch,
)
from mockyard_emulators.spinnaker.stages.manifest_ops import (
    find_artifacts,
    image_artifact,
    selector_matches,
    split_manifest_name,
)

from .harness import Harness, running
from .test_units import run_plain, statuses

ACCOUNT = KubeAccount("target-a")


@pytest.fixture
def h() -> Any:
    with running(scale=0.01) as harness:
        yield harness


# ------------------------------------------------------------------ pure helpers


def test_patch_semantics() -> None:
    obj = {"metadata": {"labels": {"a": "1", "b": "2"}},
           "spec": {"template": {"spec": {"containers": [{"name": "web", "image": "x"},
                                                         {"name": "side", "image": "y"}]}}}}
    out = strategic_patch(obj, {"metadata": {"labels": {"b": None, "c": "3"}},
                                "spec": {"template": {"spec": {"containers": [
                                    {"name": "web", "image": "z"}]}}}})
    assert out["metadata"]["labels"] == {"a": "1", "c": "3"}
    assert [c["image"] for c in out["spec"]["template"]["spec"]["containers"]] == ["z", "y"]
    merged = merge_patch(obj, {"spec": {"template": {"spec": {"containers": [{"name": "o"}]}}}})
    assert merged["spec"]["template"]["spec"]["containers"] == [{"name": "o"}]
    patched = json_patch(obj, [{"op": "add", "path": "/metadata/labels/x~1y", "value": "1"},
                               {"op": "replace", "path": "/metadata/labels/a", "value": "9"},
                               {"op": "remove", "path": "/metadata/labels/b"},
                               {"op": "test", "path": "/metadata/labels/a", "value": "9"}])
    assert patched["metadata"]["labels"] == {"a": "9", "x/y": "1"}
    with pytest.raises(PatchError):
        json_patch(obj, [{"op": "replace", "path": "/spec/nope/deep", "value": 1}])
    assert obj["metadata"]["labels"] == {"a": "1", "b": "2"}  # inputs untouched


def test_names_selectors_and_artifacts() -> None:
    assert split_manifest_name("deployment golden-web") == ("deployment", "Deployment",
                                                            "apps/v1", "golden-web")
    assert split_manifest_name("configMap c")[1] == "ConfigMap"
    assert split_manifest_name("Rollout.argoproj.io r")[1:3] == ("Rollout", "argoproj.io/v1")
    assert image_artifact("docker.io/library/python:3.12-alpine")["name"] == \
        "docker.io/library/python"
    assert image_artifact("reg:5000/x/y@sha256:abc")["name"] == "reg:5000/x/y"
    labels = {"tier": "web", "x": "1"}
    assert selector_matches(labels, [{"kind": "EQUALS", "key": "tier", "values": ["web"]}])
    assert not selector_matches(labels, [{"kind": "NOT_EQUALS", "key": "tier",
                                          "values": ["web"]}])
    assert selector_matches(labels, [{"kind": "CONTAINS", "key": "x", "values": ["2", "1"]},
                                     {"kind": "NOT_EXISTS", "key": "y"}])
    dep = {"kind": "Deployment", "spec": {"template": {"spec": {
        "containers": [{"name": "c", "image": "i:1", "envFrom": [
            {"configMapRef": {"name": "cfg-v000"}}, {"secretRef": {"name": "s"}}],
            "env": [{"name": "E", "valueFrom": {"configMapKeyRef": {"name": "k"}}}]}],
        "volumes": [{"name": "v", "configMap": {"name": "vol"}}]}}}}
    assert [(a["type"], a["name"]) for a in find_artifacts(dep)] == [
        ("docker/image", "i"), ("kubernetes/configMap", "vol"), ("kubernetes/configMap", "k"),
        ("kubernetes/configMap", "cfg-v000"), ("kubernetes/secret", "s")]
    assert find_artifacts({"kind": "ConfigMap", "data": {}}) == []


# ------------------------------------------------------------------ deployers


def test_recording_deployer_patch_and_delete() -> None:
    d = RecordingDeployer()

    async def go() -> None:
        await d.apply(ACCOUNT, {"apiVersion": "apps/v1", "kind": "Deployment",
                                "metadata": {"name": "w", "namespace": "n"},
                                "spec": {"replicas": 1, "selector": {}}})
        live = await d.patch(ACCOUNT, "Deployment", "apps/v1", "w", "n", "json",
                             [{"op": "replace", "path": "/spec/replicas", "value": 2}],
                             "kubectl patch deployment w")
        assert live["spec"]["replicas"] == 2 and live["metadata"]["generation"] == 2
        assert live["metadata"]["annotations"]["kubernetes.io/change-cause"] == \
            "kubectl patch deployment w"
        live = await d.patch(ACCOUNT, "Deployment", "apps/v1", "w", "n", "merge",
                             {"metadata": {"labels": {"x": "y"}}})
        assert live["metadata"]["annotations"]["kubernetes.io/change-cause"] == \
            "kubectl patch deployment w"  # record: false keeps the previous cause
        with pytest.raises(DeployError) as err:
            await d.patch(ACCOUNT, "Deployment", "apps/v1", "nope", "n", "strategic", {})
        assert err.value.text == ('Error from server (NotFound): deployments.apps "nope" not '
                                  'found\n')
        with pytest.raises(DeployError) as err:
            await d.patch(ACCOUNT, "Deployment", "apps/v1", "w", "n", "json",
                          [{"op": "replace", "path": "/spec/nope/deep", "value": 1}])
        assert err.value.text == "The request is invalid\n"
        assert await d.delete(ACCOUNT, "Deployment", "apps/v1", "w", "n") is True
        assert await d.delete(ACCOUNT, "Deployment", "apps/v1", "w", "n") is False

    asyncio.run(go())


FAKE_KUBECTL = """#!{python}
import json, sys
open({log!r}, "a").write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if "delete" in args:
    print("deployment.apps/w")
else:
    print(json.dumps({{"kind": "Deployment", "metadata": {{"name": "w"}}}}))
"""


def test_kubectl_deployer_arguments(tmp_path: Path) -> None:
    log = tmp_path / "log"
    exe = tmp_path / "kubectl"
    exe.write_text(FAKE_KUBECTL.format(python=sys.executable, log=str(log)))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    d = KubectlDeployer(kubectl=str(exe))
    acct = KubeAccount("a", kubeconfig="/k", context="c")

    async def go() -> None:
        live = await d.patch(acct, "Deployment", "apps/v1", "w", "n", "json",
                             [{"op": "add", "path": "/x", "value": 1}], "kubectl patch x")
        assert live["kind"] == "Deployment"
        assert await d.delete(acct, "Deployment", "apps/v1", "w", "n", cascading=False,
                              grace_period=5)

    asyncio.run(go())
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls[0] == ["--kubeconfig", "/k", "--context", "c", "patch", "Deployment.apps",
                        "w", "-n", "n", "--type", "json", "-p",
                        '[{"op":"add","path":"/x","value":1}]', "-o", "json"]
    assert calls[1][4:] == ["annotate", "Deployment.apps", "w", "-n", "n", "--overwrite",
                            "kubernetes.io/change-cause=kubectl patch x", "-o", "json"]
    assert calls[2][4:] == ["delete", "Deployment.apps", "w", "--ignore-not-found",
                            "--wait=false", "-o", "name", "-n", "n", "--cascade=orphan",
                            "--grace-period=5"]
    assert os.access(exe, os.X_OK)


# ------------------------------------------------------------------ stages and ledger


def _deploy(ns: str) -> dict[str, Any]:
    return {"refId": "1", "requisiteStageRefIds": [], "type": "deployManifest",
            "name": "Deploy", "account": "target-a", "cloudProvider": "kubernetes",
            "source": "text", "moniker": {"app": "refapp"}, "manifests": [
                {"apiVersion": "apps/v1", "kind": "Deployment",
                 "metadata": {"name": "web", "namespace": ns, "labels": {"tier": "web"}},
                 "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "web"}},
                          "template": {"metadata": {"labels": {"app": "web"}}, "spec": {
                              "containers": [{"name": "c", "image": "img:1", "envFrom": [
                                  {"configMapRef": {"name": "cfg"}}]}]}}}},
                {"apiVersion": "v1", "kind": "ConfigMap",
                 "metadata": {"name": "cfg", "namespace": ns, "labels": {"tier": "web"}},
                 "data": {"a": "b"}}]}


def _op(ref: str, type_: str, after: str, **kw: Any) -> dict[str, Any]:
    return {"refId": ref, "requisiteStageRefIds": [after], "type": type_, "name": ref,
            "account": "target-a", "cloudProvider": "kubernetes", "location": "ns", **kw}


def test_patch_find_delete_keep_the_ledger_right(h: Harness) -> None:
    ex = run_plain(h, "ops", [
        _deploy("ns"),
        _op("p", "patchManifest", "1", manifestName="deployment web", mode="static",
            source="text", patchBody=[{"metadata": {"labels": {"p": "1"}}}],
            options={"mergeStrategy": "strategic", "record": True}),
        _op("f", "findArtifactsFromResource", "p", manifestName="deployment web",
            mode="static"),
        _op("fd", "findArtifactsFromResource", "f", mode="dynamic",
            cluster="configMap cfg", criteria="newest", kind="configMap"),
        _op("d", "deleteManifest", "fd", mode="label", kinds=["configMap"],
            labelSelectors={"selectors": [{"kind": "EQUALS", "key": "tier",
                                           "values": ["web"]}]}, options={"cascading": True}),
    ])
    assert ex["status"] == "SUCCEEDED", statuses(ex)
    by = {s["refId"]: s for s in ex["stages"]}
    assert [a["type"] for a in by["f"]["outputs"]["artifacts"]] == ["docker/image",
                                                                     "kubernetes/configMap"]
    assert by["f"]["outputs"]["artifacts"][1]["name"] == "cfg-v000"
    assert by["fd"]["outputs"]["manifestName"] == "configMap cfg-v000"
    assert by["d"]["outputs"]["outputs.manifestNamesByNamespace"] == {
        "ns": ["configMap cfg-v000"]}
    ledger = {(r.kind, r.name) for r in h.emu.store.applied_records()}
    assert ledger == {("Deployment", "web")}  # the deleted ConfigMap left the ledger
    live = h.emu.deployer.objects["target-a"][("Deployment", "ns", "web")]
    assert live["metadata"]["labels"]["p"] == "1"
    assert live["metadata"]["annotations"]["kubernetes.io/change-cause"].startswith(
        "kubectl patch deployment web --kubeconfig=/opt/spinnaker/kubeconfig/config "
        "--namespace=ns --record=true --type=strategic --patch=")
    # reset deletes exactly what the emulator created and still holds
    h.reset()
    assert h.emu.deployer.objects["target-a"] == {}


def test_patch_does_not_adopt_foreign_objects(h: Harness) -> None:
    async def seed() -> None:
        await h.emu.deployer.apply(KubeAccount("target-a"), {
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "theirs", "namespace": "ns"}, "data": {}})

    asyncio.run(seed())
    ex = run_plain(h, "foreign", [
        {**_op("p", "patchManifest", "x", manifestName="configMap theirs", mode="static",
               source="text", patchBody={"metadata": {"labels": {"p": "1"}}},
               options={"mergeStrategy": "merge", "record": False}),
         "requisiteStageRefIds": []}])
    assert ex["status"] == "SUCCEEDED"
    assert list(h.emu.store.applied_records()) == []
    h.reset()
    assert ("ConfigMap", "ns", "theirs") in h.emu.deployer.objects["target-a"]


def test_unknown_account_and_missing_dynamic_target(h: Harness) -> None:
    ex = run_plain(h, "bad", [
        {**_op("p", "deleteManifest", "x", manifestName="configMap c", mode="static"),
         "requisiteStageRefIds": [], "account": "nope"},
        {**_op("q", "findArtifactsFromResource", "x", mode="dynamic", cluster="configMap c",
               criteria="newest", kind="configMap"), "requisiteStageRefIds": [],
         "failPipeline": False}])
    st = statuses(ex)
    assert st["p"] == "TERMINAL"
    exc = next(s for s in ex["stages"] if s["refId"] == "p")["context"]["exception"]
    assert exc["details"]["errors"][0].startswith("credentials not found (name: nope")
    assert st["q"] in ("STOPPED", "CANCELED")
