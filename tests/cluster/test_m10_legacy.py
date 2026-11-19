"""M10 units: Istio version families, the platform decision, legacy/mixed inventories."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeRunner, fake_fetcher

from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.components.istio import (
    LEGACY_1_10,
    MODERN,
    Istio,
    extract_charts,
    family_for,
    gateway_manifest,
    placeholder_manifests,
    plan,
)
from mockyard.cluster.environment import Environment
from mockyard.cluster.inventory import build_inventory, drift
from mockyard.cluster.probe import PROBE_IMAGE
from mockyard.cluster.profiles import load_profile, parse_profile, platform_key
from mockyard.core.errors import MockyardError, TopologyError
from mockyard.fetch.lock import Lock, dump_lock, load_lock

HOST = platform_key()
# A second host platform, different from this machine's (CI runs on linux-amd64).
OTHER_HOST = "linux-amd64" if HOST != "linux-amd64" else "darwin-arm64"
REPO = Path(__file__).resolve().parents[2]
REFERENCE = REPO / "examples" / "reference"
LEGACY = load_profile("legacy", Path("."))
MODERN_PROFILE = load_profile("modern", Path("."))
BOTH = ["linux/amd64", "linux/arm64"]
# The published arm64 pilot the packaged legacy profile pins (cloud-backports).
PILOT_REF = ("ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6@sha256:"
             "41a1a7befe22b6ddd37816956cc83ceef66c5ac6810187e323fbdf5df175f124")
PILOT_TAGGED = PILOT_REF.split("@")[0]
PILOT_ARM64 = "sha256:3fc88512c233dc08937c93e6fd4119cfc13f801900fa04ea47fa76761e78d4a0"


# -- version families ---------------------------------------------------------------------------
def test_family_selection_by_version() -> None:
    assert family_for("1.10.6") is LEGACY_1_10
    assert family_for("1.10.0") is LEGACY_1_10
    assert family_for("1.25.5") is MODERN and family_for("1.22.0") is MODERN
    with pytest.raises(MockyardError, match="Istio 1.15.3 is not supported"):
        family_for("1.15.3")
    with pytest.raises(MockyardError, match="cannot parse"):
        family_for("latest")


def test_values_per_family() -> None:
    # 1.10: pilot.image takes the full reference; global hub/tag stay (injection keeps the
    # official proxy); no CLOUD_PLATFORM (istiod 1.10 does no platform discovery).
    v = LEGACY_1_10.istiod(PILOT_TAGGED)
    assert v["pilot.image"] == PILOT_TAGGED
    assert "global.imagePullPolicy" not in v
    assert v["pilot.autoscaleEnabled"] == "false"
    assert not any("CLOUD_PLATFORM" in k for k in v) and "global.hub" not in v
    assert "pilot.image" not in LEGACY_1_10.istiod(None)
    # the 1.10 gateway chart defaults to gcr.io/istio-testing:latest: hub and tag are set
    g = LEGACY_1_10.gateway("1.10.6")
    assert g["global.hub"] == "docker.io/istio" and g["global.tag"] == "1.10.6"
    assert g["gateways.istio-ingressgateway.type"] == "ClusterIP"
    # modern is what it was before M10
    m = MODERN.istiod(None)
    assert m["pilot.env.CLOUD_PLATFORM"] == "none" and "pilot.image" not in m
    mg = MODERN.gateway("1.25.5")
    assert mg["service.type"] == "ClusterIP" and mg["env.CLOUD_PLATFORM"] == "none"
    assert "global.hub" not in mg
    assert MODERN.base_values == {"defaultRevision": "default"}
    assert dict(LEGACY_1_10.base_values) == {}


def test_gateway_object_per_family() -> None:
    old, new = gateway_manifest(LEGACY_1_10), gateway_manifest(MODERN)
    assert old["apiVersion"] == "networking.istio.io/v1beta1"  # 1.10 serves no v1
    assert old["spec"]["selector"] == {"istio": "ingressgateway"}
    assert new["apiVersion"] == "networking.istio.io/v1"
    assert new["spec"]["selector"] == {"istio": "ingress"}
    assert old["metadata"] == new["metadata"] == {"name": "mockyard-gateway",
                                                  "namespace": "istio-ingress"}


# -- the platform decision ----------------------------------------------------------------------
def test_platform_decision() -> None:
    amd = plan(LEGACY, "linux/amd64")
    assert (amd.pilot, amd.gateway, amd.note) == ("official", "real", None)
    arm = plan(LEGACY, "linux/arm64")
    assert (arm.pilot, arm.gateway, arm.pilot_image) == ("published", "placeholder", PILOT_REF)
    assert arm.note and "NOT proxied" in arm.note and "1.10.6" in arm.note
    assert f"published pilot image {PILOT_REF}" in arm.describe()
    for p in BOTH:
        m = plan(MODERN_PROFILE, p)
        assert (m.family, m.pilot, m.gateway) == (MODERN, "official", "real")
    data = LEGACY.model_dump(by_alias=True, exclude_none=True)
    del data["istio"]["native_pilot"]
    bare = parse_profile(__import__("yaml").safe_dump(data), "test")
    assert plan(bare, "linux/amd64").pilot == "official"
    with pytest.raises(MockyardError, match="pins no istio.native_pilot"):
        plan(bare, "linux/arm64")


def test_images_and_artifacts_follow_the_plan() -> None:
    i = Istio()
    assert i.images(LEGACY, platform="linux/amd64") == ["docker.io/istio/pilot:1.10.6",
                                                        "docker.io/istio/proxyv2:1.10.6"]
    assert i.images(LEGACY, platform="linux/arm64") == [PILOT_REF]
    assert i.image_platforms(LEGACY) == {PILOT_TAGGED: {"linux/arm64": PILOT_ARM64}}
    assert i.image_platforms(MODERN_PROFILE) == {}
    assert sorted(i.artifacts(LEGACY)) == ["release"]
    assert sorted(i.artifacts(MODERN_PROFILE)) == ["base", "gateway", "istiod"]
    # istiod references the declared image by tag; official images set no pilot.image
    assert Istio.pilot_image(plan(LEGACY, "linux/arm64")) == PILOT_TAGGED
    assert LEGACY_1_10.istiod(Istio.pilot_image(plan(LEGACY, "linux/arm64")))[
        "pilot.image"] == PILOT_TAGGED
    assert Istio.pilot_image(plan(LEGACY, "linux/amd64")) is None


def test_placeholder_matches_the_1_10_chart_labels() -> None:
    dep, svc = placeholder_manifests(LEGACY_1_10, "1.10.6")
    assert dep["metadata"]["name"] == svc["metadata"]["name"] == "istio-ingressgateway"
    labels = {"app": "istio-ingressgateway", "istio": "ingressgateway"}
    assert dep["spec"]["selector"]["matchLabels"] == labels == svc["spec"]["selector"]
    tpl = dep["spec"]["template"]
    assert tpl["metadata"]["labels"] == labels
    assert tpl["metadata"]["annotations"] == {"sidecar.istio.io/inject": "false"}
    c = tpl["spec"]["containers"][0]
    assert c["image"] == PROBE_IMAGE and c["imagePullPolicy"] == "IfNotPresent"
    assert "not proxied" in c["command"][-1]
    assert gateway_manifest(LEGACY_1_10)["spec"]["selector"].items() <= labels.items()


def _release_archive(path: Path) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for rel in ("manifests/charts/base", "manifests/charts/istio-control/istio-discovery",
                    "manifests/charts/gateways/istio-ingress", "manifests/charts/istio-cni"):
            data = f"name: {rel.rsplit('/', 1)[-1]}\n".encode()
            ti = tarfile.TarInfo(f"istio-1.10.6/{rel}/Chart.yaml")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        data = b"#!/bin/sh\n"
        ti = tarfile.TarInfo("istio-1.10.6/bin/istioctl")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))


def test_extract_charts_from_the_release_archive(tmp_path: Path) -> None:
    archive = tmp_path / "istio.tar.gz"
    _release_archive(archive)
    out = extract_charts(archive, tmp_path / "charts", LEGACY_1_10.chart_paths)
    assert sorted(out) == ["base", "gateway", "istiod"]
    assert (out["istiod"] / "Chart.yaml").read_text() == "name: istio-discovery\n"
    assert not (tmp_path / "charts" / "bin").exists()  # only the chart folders
    assert not (tmp_path / "charts" / "manifests/charts/istio-cni").exists()
    assert extract_charts(archive, tmp_path / "charts", LEGACY_1_10.chart_paths) == out
    with pytest.raises(MockyardError, match="has no chart"):
        extract_charts(archive, tmp_path / "other", {"x": "manifests/charts/nope"})


def test_extract_charts_one_thread_at_a_time(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    archive = tmp_path / "istio.tar.gz"
    _release_archive(archive)
    real = tarfile.TarFile.extractall
    active, peak, extractions = [0], [0], []

    def slow(self: tarfile.TarFile, *args: Any, **kwargs: Any) -> None:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            extractions.append(1)
        time.sleep(0.2)  # long enough for the other thread to arrive
        try:
            real(self, *args, **kwargs)
        finally:
            with lock:
                active[0] -= 1

    lock = threading.Lock()
    monkeypatch.setattr(tarfile.TarFile, "extractall", slow)
    with ThreadPoolExecutor(2) as ex:  # two legacy targets on a cold cache
        outs = list(ex.map(lambda _i: extract_charts(archive, tmp_path / "charts",
                                                       LEGACY_1_10.chart_paths), range(2)))
    assert outs[0] == outs[1] and peak[0] == 1 and len(extractions) == 1


def test_install_needs_the_node_platform(tmp_path: Path) -> None:
    env = Environment.load(REFERENCE / "mockyard-legacy.yaml", workspace=tmp_path,
                           runner=FakeRunner())
    with pytest.raises(MockyardError, match="needs the node platform"):
        Istio().install(env.cluster("target-a"), ComponentContext(FakeRunner(), tmp_path))


# -- environments, inventories ------------------------------------------------------------------
def _env(tmp_path: Path, topology: str, platform: str = "linux/arm64") -> Environment:
    env = Environment.load(REFERENCE / topology, workspace=tmp_path, runner=FakeRunner(),
                           fetcher=fake_fetcher(tmp_path / "cache"))
    env._node_platform = platform
    return env


def test_environment_images_per_platform(tmp_path: Path) -> None:
    env = _env(tmp_path, "mockyard-mixed.yaml")
    assert env.published_pilot_clusters() == {"target-b": PILOT_REF}
    imgs_arm = env.required_images(env.cluster("target-b"), "linux/arm64")
    imgs_amd = env.required_images(env.cluster("target-b"), "linux/amd64")
    assert "docker.io/istio/pilot:1.10.6" in imgs_amd and "docker.io/istio/pilot:1.10.6" \
        not in imgs_arm
    assert PILOT_REF in imgs_arm and PILOT_REF not in imgs_amd
    assert "docker.io/istio/pilot:1.25.5" in env.required_images(env.cluster("target-a"),
                                                                 "linux/arm64")
    env._node_platform = "linux/amd64"
    assert env.published_pilot_clusters() == {}


def test_legacy_inventory_has_everything(tmp_path: Path) -> None:
    env = _env(tmp_path, "mockyard-legacy-single.yaml")
    inv = build_inventory(env, platforms=BOTH, hosts=[HOST, OTHER_HOST])
    files = {f.name: f for f in inv.lock.files}
    kinds = [f for f in inv.lock.files if f.purpose == "kind-binary"]
    assert {f.version for f in kinds} == {"0.17.0"} and len(kinds) == 2
    assert files["istio:release"].url.endswith("/1.10.6/istio-1.10.6-linux-amd64.tar.gz")
    assert files["istio:release"].purpose == "helm-chart"
    assert files["argo-rollouts:install"].url.endswith("/v1.4.1/install.yaml")
    assert files["argo-rollouts:notifications"].version == "1.4.1"
    images = {i.ref: i for i in inv.lock.images}
    assert images["docker.io/kindest/node:v1.21.14"].digest == LEGACY.node_image.split("@")[1]
    assert images["docker.io/istio/pilot:1.10.6"].only_platforms == ["linux/amd64"]
    assert images["docker.io/istio/proxyv2:1.10.6"].only_platforms == ["linux/amd64"]
    assert images["quay.io/argoproj/argo-rollouts:v1.4.1"].only_platforms is None
    assert images["docker.io/library/python:3.12-alpine"].only_platforms is None
    assert inv.recipes == ["emulators"]
    # amd64 alone: the official images, not the published pilot
    amd = build_inventory(env, platforms=["linux/amd64"], hosts=[HOST])
    refs = {i.ref for i in amd.lock.images}
    assert "docker.io/istio/pilot:1.10.6" in refs and PILOT_TAGGED not in refs
    # the lock round-trips (only_platforms, platform pins)
    path = tmp_path / "x.lock.yaml"
    path.write_text(dump_lock(inv.lock))
    again = load_lock(path)
    assert again.image("docker.io/istio/pilot:1.10.6").only_platforms == ["linux/amd64"]
    assert again.image(PILOT_TAGGED).platforms == {"linux/arm64": PILOT_ARM64}


def test_arm64_legacy_inventory_pulls_the_published_pilot_and_builds_nothing(
        tmp_path: Path) -> None:
    env = _env(tmp_path, "mockyard-legacy-single.yaml")
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST])
    images = {i.ref: i for i in inv.lock.images}
    pub = images[PILOT_TAGGED]
    assert pub.pinned_ref == PILOT_REF  # pinned by its index digest
    assert pub.platforms == {"linux/arm64": PILOT_ARM64}  # checked by every fetch
    assert "docker.io/istio/pilot:1.10.6" not in images  # amd64 only
    assert inv.used_by[f"image {PILOT_TAGGED}"] == ["cluster main: pods"]
    # nothing that needs a Go toolchain or a source archive
    assert not any("golang" in r or "distroless" in r for r in images)
    assert not any("source" in f.name for f in inv.lock.files)
    assert inv.recipes == ["emulators"]
    assert set(inv.counts()) <= {"images", "kind-binary", "helm-chart", "manifest", "tool",
                                 "python-wheel", "os-package"}
    # offline: the image is checked like every other one before anything is created
    assert f"image {PILOT_TAGGED}" in {m.artifact for m in env.missing_artifacts()}
    empty = Lock(images=[i for i in inv.lock.images if i.ref != PILOT_TAGGED],
                 files=inv.lock.files)
    assert {d.artifact: d.state for d in drift(inv, empty)}[f"image {PILOT_TAGGED}"] == \
        "missing"


def test_mixed_inventory_has_both_profiles(tmp_path: Path) -> None:
    env = _env(tmp_path, "mockyard-mixed.yaml")
    inv = build_inventory(env, platforms=["linux/arm64"], hosts=[HOST])
    kinds = sorted(f.version or "" for f in inv.lock.files if f.purpose == "kind-binary")
    assert kinds == ["0.17.0", "0.31.0"]
    refs = {i.ref for i in inv.lock.images}
    assert {"docker.io/kindest/node:v1.21.14", "docker.io/kindest/node:v1.31.14",
            "quay.io/argoproj/argo-rollouts:v1.4.1", "quay.io/argoproj/argo-rollouts:v1.8.3",
            "docker.io/istio/pilot:1.25.5", PILOT_TAGGED} <= refs
    assert "docker.io/istio/pilot:1.10.6" not in refs  # amd64 only
    names = {f.name for f in inv.lock.files}
    assert {"istio:release", "istio:base", "istio:istiod", "istio:gateway"} <= names
    # both Rollouts versions' manifests (same names, different versions)
    assert sorted((f.name, f.version) for f in inv.lock.files if f.purpose == "manifest") == [
        ("argo-rollouts:install", "1.4.1"), ("argo-rollouts:install", "1.8.3"),
        ("argo-rollouts:notifications", "1.4.1"), ("argo-rollouts:notifications", "1.8.3")]
    assert inv.used_by["image docker.io/kindest/node:v1.21.14"] == ["cluster target-b: node "
                                                                    "image"]
    # the reverse mix: a legacy hub with modern targets needs no pilot at all
    lh = _env(tmp_path / "lh", "mockyard-mixed-legacy-hub.yaml")
    inv2 = build_inventory(lh, platforms=["linux/arm64"], hosts=[HOST])
    assert PILOT_TAGGED not in {i.ref for i in inv2.lock.images}
    assert {"0.17.0", "0.31.0"} == {f.version for f in inv2.lock.files
                                    if f.purpose == "kind-binary"}


def test_status_has_a_loud_istio_note_on_arm64(tmp_path: Path) -> None:
    env = _env(tmp_path, "mockyard-legacy.yaml")
    note = env._istio_check(env.cluster("target-a"))
    assert note is not None and note.level == "warn" and "NOT proxied" in note.detail
    assert env._istio_check(env.hub) is None
    env._node_platform = "linux/amd64"
    assert env._istio_check(env.cluster("target-a")) is None


def test_doctor_lists_the_pilot_registry(tmp_path: Path) -> None:
    from mockyard.cluster.doctor import static_hosts

    env = _env(tmp_path, "mockyard-legacy-single.yaml")
    hosts = static_hosts(env.needed(), env)
    assert {"ghcr.io", "pkg-containers.githubusercontent.com", "github.com"} <= set(hosts)
    assert "proxy.golang.org" not in hosts


# -- the profile's pilot pin ---------------------------------------------------------------------
OTHER = ("registry.example/mirror/istio-pilot:1.10.6@sha256:" + "ab" * 32)
OTHER_ARM = "sha256:" + "cd" * 32


def _pilot_profile(tmp_path: Path, image: dict | None) -> Path:
    import yaml

    data = LEGACY.model_dump(by_alias=True, exclude_none=True)
    data["name"] = "legacy-other"
    data["istio"]["native_pilot"] = {"image": image} if image is not None else {}
    path = tmp_path / "legacy-other.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_a_profile_can_pin_another_pilot_image(tmp_path: Path) -> None:
    prof = load_profile(str(_pilot_profile(
        tmp_path, {"ref": OTHER, "platforms": {"linux/arm64": OTHER_ARM}})), tmp_path)
    arm = plan(prof, "linux/arm64")
    assert (arm.pilot, arm.pilot_image) == ("published", OTHER)
    assert Istio().images(prof, platform="linux/arm64") == [OTHER]
    assert Istio().image_platforms(prof) == {OTHER.split("@")[0]: {"linux/arm64": OTHER_ARM}}
    assert plan(prof, "linux/amd64").pilot == "official"  # amd64 still runs upstream's image
    # a platform the image does not pin is refused before anything is created
    (tmp_path / "x").mkdir()
    other = load_profile(str(_pilot_profile(
        tmp_path / "x", {"ref": OTHER, "platforms": {"linux/amd64": OTHER_ARM}})), tmp_path)
    with pytest.raises(MockyardError, match="pins no linux/arm64 digest"):
        plan(other, "linux/arm64")


def test_native_pilot_requires_a_pinned_image(tmp_path: Path) -> None:
    with pytest.raises(TopologyError, match="image"):
        load_profile(str(_pilot_profile(tmp_path, None)), tmp_path)
    (tmp_path / "t").mkdir()
    with pytest.raises(TopologyError, match="ref"):
        load_profile(str(_pilot_profile(tmp_path / "t", {"ref": OTHER.split("@")[0]})),
                     tmp_path)
    data = LEGACY.model_dump(by_alias=True, exclude_none=True)
    data["istio"]["native_pilot"]["builder"] = "docker.io/library/golang:1.16.9"
    with pytest.raises(TopologyError, match="builder"):
        parse_profile(__import__("yaml").safe_dump(data), "test")
