"""M1b units: images, components, target_setup, legacy DNS, Rollout probe, CLI housekeeping."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import EXAMPLES, FakeRunner

from mockyard.cli import main as cli_main
from mockyard.cli.app import EXTENSIONS, _cli_logging, build_parser
from mockyard.cluster import dns
from mockyard.cluster.components import ArgoRollouts, Istio, Registry, default_registry, order
from mockyard.cluster.doctor import check_workspace_shared
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.environment import Environment
from mockyard.cluster.handle import _objects
from mockyard.cluster.images import (
    ImageArchive,
    ensure_node_image,
    load_archive,
    local_node_image,
    parse_ref,
)
from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.profiles import load_profile
from mockyard.cluster.rollout import RolloutProbe, virtualservice_weights
from mockyard.cluster.setup import apply_setup, parse_manifests, render
from mockyard.cluster.topology import load_topology
from mockyard.core.errors import MockyardError, TopologyError

DIGEST = "sha256:" + "ab" * 32


# -- image references and sources --------------------------------------------------------------
@pytest.mark.parametrize(
    "ref, tagged, digest",
    [
        ("python:3.12-alpine", "docker.io/library/python:3.12-alpine", None),
        ("istio/pilot:1.25.5", "docker.io/istio/pilot:1.25.5", None),
        ("quay.io/argoproj/argo-rollouts:v1.8.3", "quay.io/argoproj/argo-rollouts:v1.8.3", None),
        ("localhost:5000/x/y:1", "localhost:5000/x/y:1", None),
        (f"kindest/node:v1.31.14@{DIGEST}", "docker.io/kindest/node:v1.31.14", DIGEST),
    ],
)
def test_parse_ref(ref: str, tagged: str, digest: str | None) -> None:
    r = parse_ref(ref)
    assert r.tagged == tagged and r.digest == digest
    assert r.pinned == (f"{r.name}@{digest}" if digest else tagged)


@pytest.mark.parametrize("bad", ["python", f"python@{DIGEST}", "python:1@sha256:xyz", "Py:1"])
def test_parse_ref_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_ref(bad)


def test_ensure_node_image_pulls_by_digest_and_tags_locally() -> None:
    runner = FakeRunner()
    ref = f"kindest/node:v1.31.14@{DIGEST}"
    local = local_node_image(ref)
    assert local == "localhost/mockyard/kindest-node:v1.31.14"
    runner.on("info", stdout={"host": {"arch": "arm64"}})
    runner.on("image", "inspect", rc=1)
    runner.on(
        "image",
        "inspect",
        f"docker.io/kindest/node@{DIGEST}",
        stdout=[{"RepoDigests": [f"docker.io/kindest/node@{DIGEST}"]}],
    )
    assert ensure_node_image(ContainerEngine("podman", runner), ref) == local
    assert runner.commands("pull", "--platform", "linux/arm64")
    assert runner.commands("tag", f"docker.io/kindest/node@{DIGEST}", local)
    runner.calls.clear()
    runner.on("image", "inspect", local, stdout=[{"RepoDigests": [f"x@{DIGEST}"]}])
    assert ensure_node_image(ContainerEngine("podman", runner), ref) == local
    assert not runner.commands("pull")  # present with the pinned digest
    with pytest.raises(MockyardError, match="pinned by digest"):
        ensure_node_image(ContainerEngine("podman", runner), "kindest/node:v1")


class FakeStore:
    """The runtime's image store behind a FakeRunner: name -> image ID, with `load`, `tag`
    and `image inspect` acting on it."""

    def __init__(self, runner: FakeRunner, names: dict[str, str], loads: dict[str, str]) -> None:
        self.names = dict(names)
        runner.on("image", "inspect", fn=self.inspect)
        runner.on("load", "-i", fn=lambda argv, _i: self.load(loads))
        runner.on("tag", fn=self.tag)

    def inspect(self, argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        iid = self.names.get(argv[-1])
        return (0, json.dumps([{"Id": iid}]), "") if iid else (1, "", "no such image")

    def load(self, loads: dict[str, str]) -> tuple[int, str, str]:
        self.names.update(loads)
        return 0, "".join(f"Loaded image: {n}\n" for n in loads), ""

    def tag(self, argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        src, dst = argv[-2], argv[-1]
        self.names[dst] = self.names.get(src) or f"sha256:{src}"
        return 0, "", ""


USER_ID, OURS = "sha256:" + "11" * 32, "sha256:" + "22" * 32


def test_loading_an_archive_never_repoints_a_users_tag(tmp_path: Path) -> None:
    """`load` tags the archive's upstream name; when the user already had that tag on another
    image (their own pull of the same tag), it is put back on that image."""
    upstream, local = "docker.io/kindest/node:v1", "localhost/mockyard/kindest-node:v1"
    runner = FakeRunner()
    store = FakeStore(runner, {upstream: USER_ID}, {upstream: OURS})
    archive = ImageArchive(tmp_path / "a.tar", (upstream, f"docker.io/kindest/node@{DIGEST}"),
                           "linux/arm64")
    load_archive(ContainerEngine("podman", runner), archive, local)
    assert store.names == {upstream: USER_ID, local: OURS}
    # A tag the user did not have stays where `load` put it; the same image is left alone.
    for before in ({}, {upstream: OURS}):
        runner = FakeRunner()
        store = FakeStore(runner, before, {upstream: OURS})
        load_archive(ContainerEngine("podman", runner), archive, local)
        assert store.names == {upstream: OURS, local: OURS}
        assert len(runner.commands("tag")) == 1


def test_curl_node_image_keeps_the_users_tag(tmp_path: Path) -> None:
    upstream = "docker.io/kindest/node:v1"
    platform_digest = "sha256:" + "cd" * 32

    class Source:
        def fetch(self, ref: str, *, platform: str) -> ImageArchive:
            a = ImageArchive(tmp_path / "node.tar", (upstream,), platform)
            object.__setattr__(a, "manifest_digest", platform_digest)
            return a

    runner = FakeRunner()
    runner.on("info", stdout={"host": {"arch": "arm64"}})
    store = FakeStore(runner, {upstream: USER_ID}, {upstream: OURS})
    inspect = store.inspect

    def with_digests(argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        rc, out, err = inspect(argv, i)
        if rc == 0 and json.loads(out)[0]["Id"] == OURS:
            return 0, json.dumps([{"Id": OURS, "RepoDigests": [f"x@{platform_digest}"]}]), ""
        return rc, out, err

    runner.on("image", "inspect", fn=with_digests)
    local = ensure_node_image(ContainerEngine("podman", runner), f"kindest/node:v1@{DIGEST}",
                              Source())
    assert store.names == {upstream: USER_ID, local: OURS}


@pytest.mark.parametrize(("iid", "digests", "ok"), [
    ("cc", ["dd"], True),    # Podman 5: the archive's manifest digest is kept
    ("cc", ["ee"], True),    # Podman 6.2: its own manifest, but the same config
    ("dd", [], True),        # Docker's containerd store: the ID is the manifest digest
    ("ff", ["dd"], True),    # the manifest digest alone is enough
    ("ff", ["ee"], False),
])
@pytest.mark.parametrize("held", [True, False], ids=["already loaded", "loaded now"])
def test_loaded_node_image_is_checked_by_manifest_or_config(
        tmp_path: Path, iid: str, digests: list[str], ok: bool, held: bool) -> None:
    def sha(pair: str) -> str:
        return "sha256:" + pair * 32

    upstream, local = "docker.io/kindest/node:v1", "localhost/mockyard/kindest-node:v1"
    archive = ImageArchive(tmp_path / "node.tar", (upstream,), "linux/arm64",
                           manifest_digest=sha("dd"), config_digest=sha("cc"))
    runner = FakeRunner()
    runner.on("info", stdout={"host": {"arch": "arm64"}})
    store = FakeStore(runner, {local: sha(iid)} if held else {}, {upstream: sha(iid)})

    def inspect(argv: tuple[str, ...], i: str | None) -> tuple[int, str, str]:
        rc, out, err = store.inspect(argv, i)
        if rc:
            return rc, out, err
        # Podman prints the ID without `sha256:`
        return 0, json.dumps([{"Id": iid * 32, "RepoDigests": [
            f"{upstream}@{sha(d)}" for d in digests]}]), ""

    runner.on("image", "inspect", fn=inspect)
    source = SimpleNamespace(fetch=lambda ref, *, platform: archive)
    engine = ContainerEngine("podman", runner)
    if ok:
        assert ensure_node_image(engine, f"kindest/node:v1@{DIGEST}", source) == local
        assert len(runner.commands("load")) == (0 if held else 1)
        return
    with pytest.raises(MockyardError) as e:
        ensure_node_image(engine, f"kindest/node:v1@{DIGEST}", source)
    assert len(runner.commands("load")) == 1
    for digest in ("dd", "cc", "ee", "ff"):  # expected manifest and ID, then the reported ones
        assert sha(digest) in e.value.message


# -- components --------------------------------------------------------------------------------
def test_registry_defaults_override_and_order() -> None:
    reg = default_registry()
    assert [c.name for c in reg.resolve(["hub"], None)] == []
    assert [c.name for c in reg.resolve(["target"], None)] == ["istio", "argo-rollouts"]
    assert [c.name for c in reg.resolve(["hub", "target"], None)] == ["istio", "argo-rollouts"]
    assert [c.name for c in reg.resolve(["target"], ["argo-rollouts"])] == ["argo-rollouts"]
    assert [c.name for c in reg.resolve(["target"], [])] == []
    with pytest.raises(MockyardError, match="unknown component 'gitea'"):
        reg.resolve(["hub"], ["gitea"])
    assert [c.name for c in order([ArgoRollouts(), Istio()])] == ["istio", "argo-rollouts"]


def test_adding_a_component_is_one_registration() -> None:
    class Sink:
        name = "sink"
        after = ("argo-rollouts",)

        def check(self, profile): ...
        def images(self, profile):
            return ["docker.io/library/python:3.12-alpine"]

        def install(self, cluster, ctx): ...
        def wait_ready(self, cluster, ctx): ...

    reg = Registry([ArgoRollouts(), Istio(), Sink()])
    assert [c.name for c in reg.resolve(["target"], ["sink", "argo-rollouts"])] == [
        "argo-rollouts",
        "sink",
    ]


def test_component_images_and_legacy_istio_message() -> None:
    modern, legacy = load_profile("modern", Path(".")), load_profile("legacy", Path("."))
    assert Istio().images(modern) == [
        "docker.io/istio/pilot:1.25.5",
        "docker.io/istio/proxyv2:1.25.5",
    ]
    assert ArgoRollouts().images(legacy) == ["quay.io/argoproj/argo-rollouts:v1.4.1"]
    Istio().check(legacy)  # Istio 1.10 is installable (tests/cluster/test_m10_legacy.py)
    assert Istio().images(legacy, platform="linux/amd64") == [
        "docker.io/istio/pilot:1.10.6", "docker.io/istio/proxyv2:1.10.6"]
    assert Istio().images(legacy, platform="linux/arm64") == [  # the published arm64 pilot
        "ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6@sha256:"
        "41a1a7befe22b6ddd37816956cc83ceef66c5ac6810187e323fbdf5df175f124"]


def test_environment_validates_components(tmp_path: Path, write_topology) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n"
    bad = write_topology(base + "  t: {roles: [target], components: [nope]}\n")
    with pytest.raises(TopologyError, match="clusters.t.components: unknown component 'nope'"):
        Environment.load(bad, workspace=tmp_path, runner=FakeRunner())
    legacy = write_topology(base + "  t: {profile: legacy, roles: [target]}\n", "l.yaml")
    Environment.load(legacy, workspace=tmp_path, runner=FakeRunner()).check_components()
    runner = FakeRunner()
    ok = Environment.load(EXAMPLES / "legacy-three-cluster.yaml", workspace=tmp_path, runner=runner)
    ok.check()
    assert ok.cluster("target-a").components == ("argo-rollouts",)


def test_required_images_per_cluster(tmp_path: Path) -> None:
    env = Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=FakeRunner())
    hub, ta = env.required_images(env.hub), env.required_images(env.cluster("target-a"))
    assert hub == ["docker.io/library/python:3.12-alpine", "registry.k8s.io/kubectl:v1.31.14"]
    assert ta == [
        "docker.io/library/python:3.12-alpine",
        "docker.io/istio/pilot:1.25.5",
        "docker.io/istio/proxyv2:1.25.5",
        "quay.io/argoproj/argo-rollouts:v1.8.3",
    ]


def test_topology_images_setup_and_hash(write_topology, tmp_path: Path) -> None:
    base = "schema: 1\nname: x\nclusters:\n  hub: {roles: [hub]}\n  t: {roles: [target]}\n"
    topo = load_topology(
        write_topology(base + "images: [python:3.12-alpine, {ref: 'a/b:1', clusters: [t]}]\n")
    )
    assert [(i.ref, i.clusters) for i in topo.images.refs] == [
        ("python:3.12-alpine", None),
        ("a/b:1", ["t"]),
    ]
    for text, msg in [
        ("images: [{ref: 'a:1', clusters: [zz]}]\n", "unknown cluster 'zz'"),
        ("images: [python]\n", "needs a tag"),
        ("target_setup: [nope.yaml]\n", "target_setup[0]: file not found"),
    ]:
        with pytest.raises(TopologyError, match=msg.replace("[", r"\[")):
            load_topology(write_topology(base + text, "bad.yaml"))
    (tmp_path / "s.yaml").write_text("kind: ConfigMap\n")
    topo = load_topology(write_topology(base + "target_setup: [s.yaml]\n", "s-topo.yaml"))
    assert topo.target_setup == [(tmp_path / "s.yaml").resolve()]
    e1 = Environment.load(write_topology(base, "h1.yaml"), workspace=tmp_path, runner=FakeRunner())
    e2 = Environment.load(
        write_topology(base.replace("[target]}", "[target], components: []}"), "h2.yaml"),
        workspace=tmp_path,
        runner=FakeRunner(),
    )
    e3 = Environment.load(
        write_topology(base + "images: [python:3.12-alpine]\n", "h3.yaml"),
        workspace=tmp_path,
        runner=FakeRunner(),
    )
    assert e1.topology_hash != e2.topology_hash  # components need recreation
    assert e1.topology_hash == e3.topology_hash  # images are re-applied by `up`


# -- target_setup ------------------------------------------------------------------------------
VARS = {"cluster": "target-a", "expose.sink.url": "http://sink.corp.test:30090"}


def test_render_substitutes_and_keeps_go_templates() -> None:
    text = "url: ${expose.sink.url}/x/${ cluster }\nbody: '{{.rollout.metadata.name}} $$5'\n"
    assert render(text, VARS, "f.yaml") == (
        "url: http://sink.corp.test:30090/x/target-a\nbody: '{{.rollout.metadata.name}} $5'\n"
    )


def test_render_unknown_variable_names_file_and_line() -> None:
    with pytest.raises(MockyardError) as ei:
        render("a: 1\nb: ${clustr}\n", VARS, "setup/n.yaml")
    assert ei.value.message == "setup/n.yaml:2: unknown variable ${clustr}"
    assert ei.value.hint and "cluster" in ei.value.hint


def test_parse_manifests_rejects_non_objects() -> None:
    assert parse_manifests("---\napiVersion: v1\nkind: X\n---\n", "f") == [
        {"apiVersion": "v1", "kind": "X"}
    ]
    with pytest.raises(MockyardError, match="document 1 is not a Kubernetes object"):
        parse_manifests("- a\n", "f")


def test_example_setup_renders_for_each_target(tmp_path: Path) -> None:
    env = Environment.load(EXAMPLES / "three-cluster.yaml", workspace=tmp_path, runner=FakeRunner())
    from mockyard.cluster.setup import render_files

    for key in ("target-a", "target-b"):
        (cm,) = render_files(env.topology.target_setup, env.setup_variables(env.cluster(key)))
        svc = cm["data"]["service.webhook.mockyard"]
        assert f"url: http://rollouts-sink.corp.test:30090/rollouts/{key}" in svc
        assert f"value: {key}" in svc
        assert "{{.rollout.metadata.name}}" in cm["data"]["template.mockyard-completed"]


def test_apply_setup_restarts_rollouts_only_on_change(tmp_path: Path) -> None:
    """The restart follows the objects' data, not their resourceVersion: an apply that bumps
    the version without changing data (or finds the object already in place, as `up` leaves
    it) restarts nothing."""
    runner = FakeRunner()
    k = Kubectl(runner, tmp_path / "k")
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "argo-rollouts-notification-configmap", "namespace": "argo-rollouts"},
    }
    live = {"rv": 1, "data": {"service.webhook.x": "a"}}
    runner.on(
        "get",
        "configmap",
        fn=lambda a, i: (0, json.dumps({"metadata": {"resourceVersion": str(live["rv"])},
                                        "data": live["data"]}), ""),
    )
    runner.on("get", "deployment", "argo-rollouts", stdout={"metadata": {}})
    new_data: dict[str, str] = {}

    def apply(_a: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        live["rv"] = int(live["rv"]) + 1  # any write bumps the version
        live["data"] = dict(new_data) or live["data"]
        return 0, "", ""

    runner.on("apply", fn=apply)
    new_data.update({"service.webhook.x": "b"})
    assert apply_setup(k, [cm]) is True
    assert runner.commands("rollout", "restart", "deployment/argo-rollouts")
    runner.calls.clear()
    new_data.clear()  # same data again, new resourceVersion
    assert apply_setup(k, [cm]) is False
    assert not runner.commands("rollout")
    assert (
        apply_setup(k, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "other"}}])
        is False
    )


# -- legacy CoreDNS ----------------------------------------------------------------------------
def test_coredns_version_and_legacy_rewrite() -> None:
    assert dns.coredns_version("k8s.gcr.io/coredns/coredns:v1.8.0") == (1, 8, 0)
    assert dns.coredns_version("registry.k8s.io/coredns/coredns:v1.11.3") == (1, 11, 3)
    assert dns.coredns_version("weird") == (0,)
    rules = [dns.RewriteRule("release-api.corp.test", "my-x-hub-control-plane")]
    block = dns.render_block(rules, legacy=True)
    assert "answer auto" not in block
    assert r"name regex ^release-api\.corp\.test\.$ my-x-hub-control-plane." in block
    assert r"answer name ^my-x-hub-control-plane\.$ release-api.corp.test." in block
    assert dns.managed_rules(block) == rules
    once = dns.patch_corefile(".:53 {\n}\n", rules, legacy=True)
    assert dns.patch_corefile(once, rules, legacy=True) == once


def test_apply_rewrites_uses_legacy_syntax_for_old_coredns(tmp_path: Path) -> None:
    runner = FakeRunner()
    state = {"Corefile": ".:53 {\n}\n"}
    runner.on("get", "configmap", "coredns", fn=lambda a, i: (0, json.dumps({"data": state}), ""))
    runner.on(
        "get",
        "deployment",
        "coredns",
        stdout={
            "spec": {
                "template": {
                    "spec": {"containers": [{"image": "k8s.gcr.io/coredns/coredns:v1.8.0"}]}
                }
            }
        },
    )
    runner.on("get", "pods", stdout={"items": []})

    def patch(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        state.update(json.loads(argv[argv.index("-p") + 1])["data"])
        return 0, "", ""

    runner.on("patch", fn=patch)
    dns.apply_rewrites(Kubectl(runner, tmp_path / "k"), [dns.RewriteRule("a.t", "hub")])
    assert "name regex ^a\\.t\\.$ hub." in state["Corefile"]


# -- Rollout probe -----------------------------------------------------------------------------
def test_virtualservice_weights() -> None:
    vs = {
        "metadata": {"name": "demo"},
        "spec": {
            "http": [
                {
                    "name": "primary",
                    "route": [
                        {"destination": {"host": "demo-stable"}, "weight": 50},
                        {
                            "destination": {"host": "demo-canary.demo.svc.cluster.local"},
                            "weight": 50,
                        },
                    ],
                },
                {"name": "other", "route": [{"destination": {"host": "x"}}]},
            ]
        },
    }
    assert virtualservice_weights(vs, ["primary"], "demo", "demo-stable", "demo-canary") == {
        "demo/primary": {"stable": 50, "canary": 50}
    }
    assert virtualservice_weights(vs, [], "demo", None, None)["demo/other"] == {"x": 100}


def test_rollout_probe_state(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.on(
        "get",
        "rollouts.argoproj.io",
        "demo",
        stdout={
            "spec": {
                "strategy": {
                    "canary": {
                        "stableService": "demo-stable",
                        "canaryService": "demo-canary",
                        "trafficRouting": {
                            "istio": {"virtualService": {"name": "demo", "routes": ["primary"]}}
                        },
                    }
                }
            },
            "status": {
                "phase": "Paused",
                "pauseConditions": [{"reason": "CanaryPauseStep"}],
                "stableRS": "aaa",
                "currentPodHash": "bbb",
            },
        },
    )

    def rs(name: str, h: str, ready: int, ann: dict[str, str] | None = None) -> dict:
        return {
            "metadata": {
                "name": name,
                "labels": {"rollouts-pod-template-hash": h},
                "annotations": ann or {},
                "ownerReferences": [{"kind": "Rollout", "name": "demo"}],
            },
            "spec": {"replicas": 2},
            "status": {"readyReplicas": ready},
        }

    runner.on(
        "get",
        "replicasets",
        stdout={
            "items": [
                rs("demo-aaa", "aaa", 2),
                rs("demo-bbb", "bbb", 1),
                rs("demo-ccc", "ccc", 0, {"argo-rollouts.argoproj.io/scale-down-deadline": "t1"}),
                {"metadata": {"name": "unrelated", "ownerReferences": []}},
            ]
        },
    )
    runner.on(
        "get",
        "virtualservices.networking.istio.io",
        "demo",
        stdout={
            "metadata": {"name": "demo"},
            "spec": {
                "http": [
                    {
                        "name": "primary",
                        "route": [
                            {"destination": {"host": "demo-stable"}, "weight": 50},
                            {"destination": {"host": "demo-canary"}, "weight": 50},
                        ],
                    }
                ]
            },
        },
    )
    s = RolloutProbe(Kubectl(runner, tmp_path / "k"), "demo", "demo").state()
    assert s.phase == "Paused" and s.paused
    assert s.stable and s.stable.name == "demo-aaa" and s.stable.ready == 2
    assert s.canary and s.canary.name == "demo-bbb"
    assert [o.scale_down_deadline for o in s.old] == ["t1"]
    assert s.weights == {"demo/primary": {"stable": 50, "canary": 50}}


def test_rollout_promote_patches_status(tmp_path: Path) -> None:
    runner = FakeRunner()
    runner.on("get", "rollouts.argoproj.io", stdout={
        "spec": {"paused": True}, "status": {"pauseConditions": [{"reason": "CanaryPauseStep"}]}})
    RolloutProbe(Kubectl(runner, tmp_path / "k"), "demo", "demo").promote()
    assert runner.commands("patch", "-p", '{"spec":{"paused":false}}')
    (status,) = runner.commands("patch", "--subresource", "status")
    assert json.loads(status[-1]) == {"status": {"pauseConditions": None}}


def test_handle_objects_from_text_and_path(tmp_path: Path) -> None:
    text = "kind: A\n---\nkind: B\n"
    (tmp_path / "m.yaml").write_text(text)
    assert [o["kind"] for o in _objects(text)] == ["A", "B"]
    assert [o["kind"] for o in _objects(tmp_path / "m.yaml")] == ["A", "B"]
    assert _objects({"kind": "C"}) == [{"kind": "C"}]


# -- CLI and doctor housekeeping ---------------------------------------------------------------
def test_cli_logging_handler_is_removed(tmp_path: Path) -> None:
    loggers = [logging.getLogger(n) for n in ("mockyard", "mockyard_emulators")]
    before = [list(logger.handlers) for logger in loggers]
    cli_main(["status", "-f", str(tmp_path / "missing.yaml")])
    cli_main(["status", "-f", str(tmp_path / "missing.yaml")])
    assert [logger.handlers for logger in loggers] == before


def test_cli_logs_what_the_emulators_package_says(capsys) -> None:
    with _cli_logging(verbose=False):
        logging.getLogger("mockyard_emulators.ghes").info("seeded")
    assert capsys.readouterr().err.endswith("] seeded\n")


def test_mock_extension_registers_lazily() -> None:
    assert "mock" in EXTENSIONS
    args = build_parser(["mock"]).parse_args(["mock", "check", "--json"])
    assert callable(args.func)
    code = (
        "import sys; from mockyard.cli.app import build_parser; build_parser(['up']); "
        "print('mockyard.mocks.cli' in sys.modules, 'starlette' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False False"


def test_doctor_workspace_sentinel(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("mockyard.cluster.doctor.sys.platform", "darwin")
    monkeypatch.setattr("mockyard.cluster.engine.sys.platform", "darwin")
    runner = FakeRunner()

    def cat(argv: tuple[str, ...], _i: str | None) -> tuple[int, str, str]:
        path = Path(argv[-1].split(" ", 1)[1].strip("'"))
        return (0, path.read_text(), "") if path.exists() else (1, "", "no such file")

    runner.on("machine", "ssh", fn=cat)
    check = check_workspace_shared(ContainerEngine("podman", runner), tmp_path)
    assert check and check.level == "ok"
    assert not list((tmp_path / ".mockyard").iterdir())  # sentinel removed
    runner.on("machine", "ssh", rc=1, stderr="No such file")
    check = check_workspace_shared(ContainerEngine("podman", runner), tmp_path)
    assert check and check.level == "fail" and "not visible inside the Podman VM" in check.detail
    assert check_workspace_shared(ContainerEngine("docker", runner), tmp_path) is None
