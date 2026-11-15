"""`mockyard dev`: takeover planning, the record, restore steps, liveness and the status line."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeRunner

from mockyard.cluster import devbridge_env as de
from mockyard.cluster import devtakeover as dt
from mockyard.cluster.kubectl import Kubectl
from mockyard.core.errors import MockyardError

LABELS = {"app.kubernetes.io/name": "release-api"}


def deployment(**over: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "release-api", "namespace": "app"},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": dict(LABELS)},
            "template": {
                "metadata": {"labels": {**LABELS, "tier": "api"}},
                "spec": {
                    "containers": [
                        {"name": "sidecar", "image": "busybox", "ports": [
                            {"name": "metrics", "containerPort": 9090}]},
                        {"name": "standin", "image": "emu:1", "ports": [
                            {"name": "http", "containerPort": 8080},
                            {"name": "dns", "containerPort": 5353, "protocol": "UDP"}]},
                    ],
                    "dnsPolicy": "ClusterFirst",
                    "dnsConfig": {"options": [{"name": "ndots", "value": "2"}]},
                },
            },
        },
    }
    d["spec"].update(over)
    return d


def service(name: str, selector: dict[str, str] | None, ports: list[dict[str, Any]],
            **spec: Any) -> dict[str, Any]:
    s: dict[str, Any] = {"metadata": {"name": name, "namespace": "app"},
                         "spec": {"ports": ports, **spec}}
    if selector is not None:
        s["spec"]["selector"] = selector
    return s


SERVICES = [
    service("release-api", LABELS, [{"name": "http", "port": 8080, "targetPort": "http"}]),
    service("rollouts-sink", LABELS, [{"port": 8080, "targetPort": "http"}]),
    service("rollouts-sink-nodeport", LABELS, [{"port": 8080, "targetPort": 8080,
                                                "nodePort": 30090}], type="NodePort"),
    service("metrics", {"tier": "api"}, [{"port": 80, "targetPort": "metrics"}]),
    service("other", {"app": "other"}, [{"port": 80}]),
    service("manual", None, [{"port": 80}]),
    service("dns", LABELS, [{"port": 53, "targetPort": "dns", "protocol": "UDP"}]),
]


def test_parse_workload_accepts_deployments_only() -> None:
    assert dt.parse_workload("release-api") == "release-api"
    assert dt.parse_workload("deployment/release-api") == "release-api"
    assert dt.parse_workload("deploy/x") == "x"
    for bad in ("statefulset/db", "rollout/release-app", "sts/x", "ds/agent"):
        with pytest.raises(MockyardError, match="Deployments only"):
            dt.parse_workload(bad)
    with pytest.raises(MockyardError, match="give a Deployment"):
        dt.parse_workload("cronjob/x")


def test_plan_selects_services_resolves_named_ports_and_skips_udp() -> None:
    plan = dt.plan_takeover(deployment(), SERVICES)
    assert plan.services == ["dns", "metrics", "release-api", "rollouts-sink",
                             "rollouts-sink-nodeport"]
    targets = {(p.service, p.port): (p.target, p.target_name) for p in plan.ports}
    assert targets == {("release-api", 8080): (8080, "http"),
                       ("rollouts-sink", 8080): (8080, "http"),
                       ("rollouts-sink-nodeport", 8080): (8080, None),
                       ("metrics", 80): (9090, "metrics")}
    assert next(p for p in plan.ports if p.node_port).node_port == 30090
    assert plan.listen == [8080, 9090]
    assert plan.container == "standin"  # owns 8080 (ties: the first one with target ports)
    assert any("53/UDP" in n for n in plan.notes)
    assert plan.labels == {**LABELS, "tier": "api"}
    assert plan.replicas == 1 and plan.bridge == "release-api-mockyard-dev"


def test_plan_bridge_ports_keep_names_and_avoid_the_agent_port() -> None:
    d = deployment()
    d["spec"]["template"]["spec"]["containers"][1]["ports"].append(
        {"name": "admin", "containerPort": 7070})
    plan = dt.plan_takeover(d, SERVICES)
    names = {p.get("name"): p["containerPort"] for p in plan.container_ports}
    assert names["http"] == 8080 and names["metrics"] == 9090 and names["admin"] == 7070
    assert plan.agent_port == 7071 and names["mockyard-dev"] == 7071
    assert all(p["protocol"] == "TCP" for p in plan.container_ports)


def test_plan_with_unknown_target_name_and_no_services() -> None:
    plan = dt.plan_takeover(deployment(), [
        service("x", LABELS, [{"port": 80, "targetPort": "nope"}])])
    assert plan.ports == [] and any("'nope'" in n for n in plan.notes)
    plan = dt.plan_takeover(deployment(), [])
    assert plan.services == [] and any("no Service selects" in n for n in plan.notes)


def test_plan_container_choice_and_explicit_container() -> None:
    assert dt.plan_takeover(deployment(), SERVICES, container="sidecar").container == "sidecar"
    with pytest.raises(MockyardError, match="no container 'web'"):
        dt.plan_takeover(deployment(), SERVICES, container="web")


@pytest.mark.parametrize(("kind", "obj", "message"), [
    ("hpa", {"metadata": {"name": "ra"}, "spec": {"scaleTargetRef": {
        "kind": "Deployment", "name": "release-api"}}}, "HorizontalPodAutoscaler ra"),
    ("rollout", {"metadata": {"name": "ro"}, "spec": {"workloadRef": {
        "kind": "Deployment", "name": "release-api"}}}, "Argo Rollouts Rollout ro"),
])
def test_plan_refuses_autoscaled_and_rollouts_managed(kind: str, obj: dict[str, Any],
                                                       message: str) -> None:
    kw = {"hpas": [obj]} if kind == "hpa" else {"rollouts": [obj]}
    with pytest.raises(MockyardError, match=message):
        dt.plan_takeover(deployment(), SERVICES, **kw)  # type: ignore[arg-type]
    other = json.loads(json.dumps(obj).replace("release-api", "other"))
    kw = {"hpas": [other]} if kind == "hpa" else {"rollouts": [other]}
    dt.plan_takeover(deployment(), SERVICES, **kw)  # type: ignore[arg-type]


def test_plan_refuses_a_controlled_deployment() -> None:
    d = deployment()
    d["metadata"]["ownerReferences"] = [{"kind": "Operator", "name": "op", "controller": True}]
    with pytest.raises(MockyardError, match="controlled by Operator/op"):
        dt.plan_takeover(d, SERVICES)


def test_adopted_record_keeps_the_original_replicas() -> None:
    rec = dt.new_record(replicas=3, session="s", bridge="b", cluster="hub", agent_port=7070)
    plan = dt.plan_takeover(deployment(replicas=0), SERVICES, record=rec)
    assert plan.replicas == 3


def test_bridge_objects() -> None:
    d = deployment()
    plan = dt.plan_takeover(d, SERVICES)
    secret, cm, pod = dt.bridge_objects(plan, d, image="emu:1", token="tok",
                                        version="9.9", session="sess")
    assert secret["stringData"] == {"token": "tok"}
    assert {o["metadata"]["labels"][dt.BRIDGE_LABEL] for o in (secret, cm, pod)} == {
        "release-api"}
    labels = pod["metadata"]["labels"]
    assert all(labels[k] == v for k, v in plan.labels.items())  # Services select it
    for s in SERVICES[:4]:
        assert dt.selects(s, labels)
    c = pod["spec"]["containers"][0]
    assert c["image"] == "emu:1" and c["command"][:3] == ["python3", "-m",
                                                            "mockyard.devbridge.server"]
    assert c["command"][3:] == ["--port", "7070", "--listen", "8080", "--listen", "9090"]
    assert c["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": 7070}
    token_env = next(e for e in c["env"] if e["name"] == "MOCKYARD_DEVBRIDGE_TOKEN")
    assert token_env["valueFrom"]["secretKeyRef"] == {"name": plan.bridge, "key": "token"}
    assert pod["spec"]["dnsConfig"] == d["spec"]["template"]["spec"]["dnsConfig"]
    assert pod["spec"]["automountServiceAccountToken"] is False
    # the server code comes from this checkout, with a stub package
    items = {i["path"]: i["key"] for i in pod["spec"]["volumes"][0]["configMap"]["items"]}
    assert set(items) == {"mockyard/__init__.py", "mockyard/devbridge/__init__.py",
                          "mockyard/devbridge/wire.py", "mockyard/devbridge/server.py"}
    assert "__version__ = '9.9'" in cm["data"][items["mockyard/__init__.py"]]
    assert "class Server" in cm["data"]["server.py"]


def test_bridge_name_fits_a_label() -> None:
    assert dt.bridge_name("x" * 63).endswith(dt.SUFFIX)
    assert len(dt.bridge_name("x" * 63)) == 63


def test_record_roundtrip_and_patch() -> None:
    rec = dt.new_record(replicas=2, session="abc", bridge="b", cluster="hub", agent_port=7071)
    d = deployment()
    d["metadata"]["annotations"] = {dt.ANNOTATION: rec.to_json()}
    back = dt.record_of(d)
    assert back == rec
    assert dt.record_patch(rec)["metadata"]["labels"] == {dt.ANNOTATION: "true"}
    assert dt.record_patch(None) == {"metadata": {"labels": {dt.ANNOTATION: None},
                                                  "annotations": {dt.ANNOTATION: None}}}
    d["metadata"]["annotations"] = {dt.ANNOTATION: "{broken"}
    assert dt.record_of(d) is not None  # still restorable (1 replica)
    assert dt.record_of(deployment()) is None


# ----------------------------------------------------------------------------- liveness


def rec(**kw: Any) -> dt.TakeoverRecord:
    base = dict(replicas=1, session="s", user="me", host="laptop", pid=42,
                started="2026-11-14T10:00:00Z", bridge="release-api-mockyard-dev",
                cluster="hub")
    base.update(kw)
    return dt.TakeoverRecord(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(("record", "alive", "agent", "ready", "state"), [
    (rec(), True, {"identity": {}}, True, "active"),
    (rec(), True, None, True, "connecting"),
    (rec(), False, {"identity": {}}, True, "stale"),
    (rec(), False, None, None, "stale"),
    (rec(), True, None, False, "stale"),
    (rec(host="other"), None, None, True, "unknown"),
    (rec(host="other"), None, {"identity": {}}, True, "active"),
    (rec(kept=True), False, None, True, "kept"),
    (rec(kept=True), False, {"identity": {}}, True, "kept"),  # the server has not noticed yet
])
def test_judge(record: dt.TakeoverRecord, alive: bool | None, agent: Any, ready: bool | None,
               state: str) -> None:
    live = dt.judge(record, this_host="laptop", process_alive=alive, agent=agent,
                    bridge_ready=ready)
    assert live.state == state
    assert dt.check_level(live) == ("warn" if state in ("active", "connecting") else "fail")


def test_status_lines() -> None:
    stop = dt.stop_command("release-api", "app", "hub", "hub")
    assert stop == "mockyard dev release-api -n app --stop"
    assert dt.stop_command("x", "default", "target-a", "hub") == \
        "mockyard dev x --cluster target-a --stop"
    live = dt.judge(rec(), this_host="laptop", process_alive=True, agent={"a": 1},
                    bridge_ready=True)
    line = dt.status_line("app", "release-api", live, here=True, stop=stop)
    assert line.startswith("app/release-api is served from this laptop by mockyard dev "
                           "(pid 42 on this machine")
    live = dt.judge(rec(), this_host="laptop", process_alive=False, agent=None,
                    bridge_ready=True)
    line = dt.status_line("app", "release-api", live, here=True, stop=stop)
    assert "is no longer running: stale: run `mockyard dev release-api -n app --stop`" in line


# ----------------------------------------------------------------------------- restore


def kubectl_with(runner: FakeRunner, tmp_path: Path) -> Kubectl:
    return Kubectl(runner, tmp_path / "kc.yaml")


def test_restore_scales_back_waits_then_deletes_bridge_then_record(tmp_path: Path) -> None:
    r = FakeRunner()
    d = deployment(replicas=0)
    d["metadata"]["annotations"] = {dt.ANNOTATION: rec(replicas=2).to_json()}
    r.on("get", "deployment", "release-api", stdout=d)
    r.on("get", "pods,secrets,configmaps", stdout={"items": [
        {"kind": "Pod", "metadata": {"name": "release-api-mockyard-dev"}},
        {"kind": "Secret", "metadata": {"name": "release-api-mockyard-dev"}}]})
    res = de.restore(kubectl_with(r, tmp_path), "app", "release-api")
    order = [c[0] for c in r.calls]
    steps = [next((w for w in ("scale", "rollout", "delete", "patch") if w in argv), None)
             for argv in order]
    steps = [s for s in steps if s]
    assert steps == ["scale", "rollout", "delete", "patch"]
    scale = r.commands("scale")[0]
    assert "--replicas=2" in scale and "deployment/release-api" in scale
    patch = r.commands("patch")[0]
    assert json.loads(patch[patch.index("-p") + 1]) == dt.record_patch(None)
    assert res.replicas == 2 and res.deleted == ["pod/release-api-mockyard-dev",
                                                  "secret/release-api-mockyard-dev"]


def test_restore_is_idempotent_without_record(tmp_path: Path) -> None:
    r = FakeRunner()
    r.on("get", "deployment", "release-api", stdout=deployment())
    res = de.restore(kubectl_with(r, tmp_path), "app", "release-api")
    assert not res.found and r.commands("scale") == [] and r.commands("patch") == []


def test_restore_with_zero_original_replicas_does_not_wait(tmp_path: Path) -> None:
    r = FakeRunner()
    d = deployment(replicas=0)
    d["metadata"]["annotations"] = {dt.ANNOTATION: rec(replicas=0).to_json()}
    r.on("get", "deployment", "release-api", stdout=d)
    de.restore(kubectl_with(r, tmp_path), "app", "release-api")
    assert r.commands("scale") == [] and r.commands("rollout") == []
    assert r.commands("patch")


# ----------------------------------------------------------------------------- local session


def test_session_lock_and_liveness(tmp_path: Path) -> None:
    d = tmp_path / "s"
    assert de.lock_alive(d) is None
    lock = de.SessionLock(d)
    assert lock.acquire()
    assert de.lock_alive(d) is True
    assert not de.SessionLock(d).acquire()
    lock.release()
    assert de.lock_alive(d) is False


def test_session_files_are_private_and_cleaned(tmp_path: Path) -> None:
    d = tmp_path / "s"
    env_file = tmp_path / "app.env"
    env_file.write_text(f"{de.ENV_FILE_MARK} app/x\nA=1\n")
    other = tmp_path / "mine.env"
    other.write_text("A=1\n")
    de.write_session(d, {"session": "x", "env_file": str(env_file)})
    assert (d / de.SESSION_FILE).stat().st_mode & 0o777 == 0o600
    assert d.stat().st_mode & 0o777 == 0o700
    (d / "files" / "etc").mkdir(parents=True)
    (d / "files" / "etc" / "secret").write_text("s")
    removed = de.clean_session(d)
    assert not (d / "files").exists() and not env_file.exists()
    assert str(env_file) in removed and not (d / de.SESSION_FILE).exists()
    de.write_session(d, {"session": "x", "env_file": str(other)})
    de.clean_session(d)
    assert other.exists()  # not ours: never removed
