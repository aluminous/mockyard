"""`mockyard dev`: taking a Deployment over for a process on the laptop, and giving it back.

Pure planning, no I/O: what to refuse, which Services and ports, the bridge objects, the record
kept in the cluster, the restore steps, and how a takeover's liveness is judged. The calls to the
cluster are in `mockyard.cluster.devbridge_env`; the command is `mockyard.cli.dev`.

How a takeover works (docs/dev-bridge.md, "Takeover"):

1. The Deployment gets the label `mockyard.dev/takeover` and the annotation of the same name: a
   JSON record with its original replica count and who took it over (session, user, host, pid).
   The record is written first, so every later crash leaves something restorable.
2. A bridge Pod `<name>-mockyard-dev` runs `python3 -m mockyard.devbridge.server` with the pod
   template's labels (every Service, and anything else, that selects the application's pods
   selects it too), the template's named container ports (named `targetPort`s resolve), and
   listens on every target port. Its code comes from a ConfigMap (the laptop's own Mockyard
   source, so both sides always speak the same protocol); the token from a Secret.
3. Once the bridge Pod is Ready, the Deployment is scaled to 0.

Restore is the reverse: scale back, wait until Ready, delete the bridge objects, remove the
record. Services are never edited.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mockyard.core.errors import MockyardError

ANNOTATION = "mockyard.dev/takeover"
"""On the Deployment: the JSON record (also a label, value `true`, for listing)."""
BRIDGE_LABEL = "mockyard.dev/bridge"
"""On the bridge Pod, value: the Deployment's name."""
SUFFIX = "-mockyard-dev"
DEFAULT_AGENT_PORT = 7070
CODE_DIR = "/opt/mockyard-dev"
RECORD_VERSION = 1
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

KINDS = {"deployment": "deployment", "deploy": "deployment", "deployments": "deployment",
         "deployment.apps": "deployment"}
OTHER_KINDS = {"statefulset", "sts", "statefulsets", "daemonset", "ds", "daemonsets",
               "rollout", "rollouts", "rollouts.argoproj.io", "replicaset", "rs", "pod", "po"}


def parse_workload(text: str) -> str:
    """`release-api` or `deployment/release-api` -> the Deployment's name."""
    kind, sep, name = text.partition("/")
    if not sep:
        kind, name = "deployment", text
    if kind.lower() in OTHER_KINDS:
        raise MockyardError(
            f"mockyard dev takes over Deployments only, not {kind}/{name}",
            hint="run the workload in the cluster as it is, or move it to a Deployment")
    if kind.lower() not in KINDS or not name:
        raise MockyardError(f"cannot take over {text!r}: give a Deployment as <name> or "
                            "deployment/<name>")
    return name


def bridge_name(name: str) -> str:
    """`<name>-mockyard-dev`, shortened to a DNS label."""
    if len(name) + len(SUFFIX) <= 63:
        return name + SUFFIX
    return name[: 63 - len(SUFFIX)].rstrip("-") + SUFFIX


# ----------------------------------------------------------------------------- planning


@dataclass(frozen=True)
class ServicePort:
    service: str
    port: int
    target: int
    """The container port the Service sends to (named target ports resolved)."""
    target_name: str | None = None
    node_port: int | None = None
    service_type: str = "ClusterIP"


@dataclass
class TakeoverPlan:
    namespace: str
    name: str
    replicas: int
    container: str
    labels: dict[str, str]
    services: list[str]
    ports: list[ServicePort]
    listen: list[int]
    """Target ports the bridge listens on (sorted)."""
    container_ports: list[dict[str, Any]]
    """Ports declared on the bridge container: the template's named ports + the agent port."""
    agent_port: int
    notes: list[str] = field(default_factory=list)

    @property
    def bridge(self) -> str:
        return bridge_name(self.name)

    @property
    def workload(self) -> str:
        return f"{self.namespace}/{self.name}"


def _template(deploy: Mapping[str, Any]) -> dict[str, Any]:
    return dict((deploy.get("spec") or {}).get("template") or {})


def pod_spec(deploy: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_template(deploy).get("spec") or {})


def template_labels(deploy: Mapping[str, Any]) -> dict[str, str]:
    labels = dict((_template(deploy).get("metadata") or {}).get("labels") or {})
    labels.pop("pod-template-hash", None)
    return labels


def selects(service: Mapping[str, Any], labels: Mapping[str, str]) -> bool:
    """True when the Service's selector is non-empty and matches these labels."""
    sel = (service.get("spec") or {}).get("selector") or {}
    return bool(sel) and all(labels.get(k) == v for k, v in sel.items())


def named_ports(spec: Mapping[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for c in spec.get("containers") or []:
        for p in c.get("ports") or []:
            if p.get("name") and p.get("containerPort"):
                out.setdefault(str(p["name"]), int(p["containerPort"]))
    return out


def _refusals(name: str, namespace: str, deploy: Mapping[str, Any],
              hpas: Sequence[Mapping[str, Any]], rollouts: Sequence[Mapping[str, Any]]) -> None:
    for o in (deploy.get("metadata") or {}).get("ownerReferences") or []:
        if o.get("controller"):
            raise MockyardError(
                f"deployment/{name} in {namespace} is controlled by {o.get('kind')}/"
                f"{o.get('name')}, which would undo the takeover (scale to 0)",
                hint="mockyard dev takes over Deployments that nothing else manages")
    for h in hpas:
        ref = (h.get("spec") or {}).get("scaleTargetRef") or {}
        if ref.get("kind") == "Deployment" and ref.get("name") == name:
            raise MockyardError(
                f"deployment/{name} in {namespace} is scaled by HorizontalPodAutoscaler "
                f"{(h.get('metadata') or {}).get('name')}: it would scale the application back "
                "up while it runs on the laptop (not supported)",
                hint="delete the autoscaler for the debugging session, or run the application "
                "in the cluster")
    for r in rollouts:
        ref = (r.get("spec") or {}).get("workloadRef") or {}
        if ref.get("kind") == "Deployment" and ref.get("name") == name:
            raise MockyardError(
                f"deployment/{name} in {namespace} is the workloadRef of Argo Rollouts Rollout "
                f"{(r.get('metadata') or {}).get('name')}: Rollouts-managed workloads are not "
                "supported by mockyard dev",
                hint="run the application in the cluster, or take over a plain Deployment")


def choose_container(spec: Mapping[str, Any], targets: Sequence[int],
                     wanted: str | None = None) -> str:
    containers = [c for c in spec.get("containers") or []]
    if not containers:
        raise MockyardError("the Deployment's pod template has no containers")
    names = [str(c.get("name")) for c in containers]
    if wanted is not None:
        if wanted not in names:
            raise MockyardError(f"no container {wanted!r} in the pod template (containers: "
                                f"{', '.join(names)})")
        return wanted
    def score(c: Mapping[str, Any]) -> int:
        """Service ports that end up in this container (most wins; then the first)."""
        own = {p.get("containerPort") for p in c.get("ports") or []}
        return sum(1 for t in targets if t in own)
    best = max(containers, key=score)
    return str(best.get("name")) if score(best) else names[0]


def plan_takeover(deploy: Mapping[str, Any], services: Sequence[Mapping[str, Any]], *,
                  hpas: Sequence[Mapping[str, Any]] = (),
                  rollouts: Sequence[Mapping[str, Any]] = (),
                  container: str | None = None,
                  agent_port: int = DEFAULT_AGENT_PORT,
                  record: TakeoverRecord | None = None) -> TakeoverPlan:
    """What a takeover of this Deployment does; raises `MockyardError` for what is refused.

    `record`: an existing (stale) takeover being adopted: its original replica count wins over
    the current one (which is 0 by then)."""
    meta = deploy.get("metadata") or {}
    name, namespace = str(meta.get("name")), str(meta.get("namespace") or "default")
    _refusals(name, namespace, deploy, hpas, rollouts)
    spec = pod_spec(deploy)
    labels = template_labels(deploy)
    names = named_ports(spec)
    notes: list[str] = []
    ports: list[ServicePort] = []
    chosen: list[str] = []
    for svc in sorted(services, key=lambda s: str((s.get("metadata") or {}).get("name"))):
        if not selects(svc, labels):
            continue
        sname = str((svc.get("metadata") or {}).get("name"))
        sspec = svc.get("spec") or {}
        chosen.append(sname)
        for p in sspec.get("ports") or []:
            proto = p.get("protocol") or "TCP"
            tp = p.get("targetPort", p.get("port"))
            if isinstance(tp, str) and not tp.isdigit():
                if tp not in names:
                    notes.append(f"Service {sname} port {p.get('port')} targets port name "
                                 f"{tp!r}, which no container declares: not relayed")
                    continue
                target, tname = names[tp], tp
            else:
                target, tname = int(tp), None
            if proto != "TCP":
                notes.append(f"Service {sname} port {p.get('port')}/{proto}: only TCP is "
                             "relayed to the laptop")
                continue
            ports.append(ServicePort(sname, int(p["port"]), target, tname,
                                     p.get("nodePort"), sspec.get("type") or "ClusterIP"))
    if not chosen:
        notes.append("no Service selects the pods: nothing in the cluster calls this "
                     "application by Service (the takeover still stops its pods)")
    listen = sorted({p.target for p in ports})
    cname = choose_container(spec, [p.target for p in ports], container)
    declared: list[dict[str, Any]] = []
    seen: set[int] = set()
    for c in spec.get("containers") or []:
        for p in c.get("ports") or []:
            num = p.get("containerPort")
            if not num or num in seen or (p.get("protocol") or "TCP") != "TCP":
                continue
            seen.add(int(num))
            entry: dict[str, Any] = {"containerPort": int(num), "protocol": "TCP"}
            if p.get("name"):
                entry["name"] = p["name"]
            declared.append(entry)
    for num in listen:
        if num not in seen:
            seen.add(num)
            declared.append({"containerPort": num, "protocol": "TCP"})
    while agent_port in seen:
        agent_port += 1
    used_names = {p.get("name") for p in declared}
    declared.append({"containerPort": agent_port, "protocol": "TCP",
                     "name": "mockyard-dev" if "mockyard-dev" not in used_names else "mydev"})
    replicas = int((deploy.get("spec") or {}).get("replicas", 1) or 0)
    if record is not None:
        replicas = record.replicas
    return TakeoverPlan(namespace, name, replicas, cname, labels, chosen, ports, listen,
                        declared, agent_port, notes)


# ----------------------------------------------------------------------------- objects


def server_code(version: str) -> dict[str, tuple[str, bytes]]:
    """ConfigMap key -> (path below CODE_DIR, content): the server and its protocol module
    from this Mockyard, with a stub package (the server needs nothing else)."""
    from mockyard import devbridge

    src = Path(devbridge.__file__).parent
    stub = (f'"""Mockyard dev bridge server only (shipped by `mockyard dev`)."""\n'
            f"__version__ = {version!r}\n").encode()
    return {
        "mockyard-init.py": ("mockyard/__init__.py", stub),
        "devbridge-init.py": ("mockyard/devbridge/__init__.py",
                              (src / "__init__.py").read_bytes()),
        "wire.py": ("mockyard/devbridge/wire.py", (src / "wire.py").read_bytes()),
        "server.py": ("mockyard/devbridge/server.py", (src / "server.py").read_bytes()),
    }


def bridge_objects(plan: TakeoverPlan, deploy: Mapping[str, Any], *, image: str, token: str,
                   version: str, session: str) -> list[dict[str, Any]]:
    """Secret (token), ConfigMap (server code) and the bridge Pod."""
    name, ns = plan.bridge, plan.namespace
    common = {"app.kubernetes.io/managed-by": "mockyard-dev", BRIDGE_LABEL: plan.name}
    code = server_code(version)
    secret = {"apiVersion": "v1", "kind": "Secret",
              "metadata": {"name": name, "namespace": ns, "labels": common},
              "type": "Opaque", "stringData": {"token": token}}
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": name, "namespace": ns, "labels": common},
          "data": {k: v.decode() for k, (_, v) in code.items()}}
    spec = pod_spec(deploy)
    args = ["-m", "mockyard.devbridge.server", "--port", str(plan.agent_port)]
    for p in plan.listen:
        args += ["--listen", str(p)]
    pod_spec_out: dict[str, Any] = {
        "terminationGracePeriodSeconds": 2,
        "enableServiceLinks": False,
        "automountServiceAccountToken": False,
        "containers": [{
            "name": "bridge",
            "image": image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["python3", *args],
            "env": [
                {"name": "PYTHONPATH", "value": CODE_DIR},
                {"name": "PYTHONUNBUFFERED", "value": "1"},
                {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
                {"name": "MOCKYARD_DEVBRIDGE_TOKEN",
                 "valueFrom": {"secretKeyRef": {"name": name, "key": "token"}}},
            ],
            "ports": plan.container_ports,
            "readinessProbe": {"httpGet": {"path": "/healthz", "port": plan.agent_port},
                               "periodSeconds": 1, "failureThreshold": 3},
            "volumeMounts": [{"name": "mockyard-dev-code", "mountPath": CODE_DIR,
                              "readOnly": True}],
            "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                          "limits": {"memory": "256Mi"}},
        }],
        "volumes": [{"name": "mockyard-dev-code", "configMap": {
            "name": name, "items": [{"key": k, "path": p} for k, (p, _) in code.items()]}}],
    }
    # resolve names as the application's pod would (search list, ndots, host aliases), and
    # run where it may run
    for key in ("dnsPolicy", "dnsConfig", "hostAliases", "nodeSelector", "tolerations",
                "imagePullSecrets", "priorityClassName"):
        if spec.get(key) is not None:
            pod_spec_out[key] = spec[key]
    pod = {"apiVersion": "v1", "kind": "Pod",
           "metadata": {"name": name, "namespace": ns,
                        "labels": {**plan.labels, **common},
                        "annotations": {ANNOTATION + "-of": f"deployment/{plan.name}",
                                        ANNOTATION + "-session": session}},
           "spec": pod_spec_out}
    return [secret, cm, pod]


# ----------------------------------------------------------------------------- the record


@dataclass
class TakeoverRecord:
    """What the cluster keeps on the Deployment (annotation `mockyard.dev/takeover`)."""

    replicas: int
    session: str
    user: str
    host: str
    pid: int
    started: str
    bridge: str
    cluster: str
    agent_port: int = DEFAULT_AGENT_PORT
    kept: bool = False
    """`mockyard dev --keep` ended without restoring (intentionally parked)."""
    version: int = RECORD_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> TakeoverRecord:
        data = json.loads(text)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def since(self) -> str:
        try:
            t = datetime.fromisoformat(self.started.replace("Z", "+00:00"))
        except ValueError:
            return self.started
        return t.astimezone().strftime("%H:%M:%S")


def new_record(*, replicas: int, session: str, bridge: str, cluster: str,
               agent_port: int) -> TakeoverRecord:
    try:
        import getpass

        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - informational
        user = "?"
    return TakeoverRecord(replicas=replicas, session=session, user=user,
                          host=socket.gethostname(), pid=os.getpid(),
                          started=datetime.now(UTC).isoformat(timespec="seconds")
                          .replace("+00:00", "Z"),
                          bridge=bridge, cluster=cluster, agent_port=agent_port)


def record_of(deploy: Mapping[str, Any]) -> TakeoverRecord | None:
    text = ((deploy.get("metadata") or {}).get("annotations") or {}).get(ANNOTATION)
    if not text:
        return None
    try:
        return TakeoverRecord.from_json(text)
    except (ValueError, TypeError):
        return TakeoverRecord(replicas=1, session="?", user="?", host="?", pid=0,
                              started="?", bridge=bridge_name(
                                  str((deploy.get("metadata") or {}).get("name"))),
                              cluster="?")


def record_patch(record: TakeoverRecord | None) -> dict[str, Any]:
    """A merge patch that sets (or, with None, removes) the label and the annotation."""
    if record is None:
        return {"metadata": {"labels": {ANNOTATION: None}, "annotations": {ANNOTATION: None}}}
    return {"metadata": {"labels": {ANNOTATION: "true"},
                         "annotations": {ANNOTATION: record.to_json()}}}


# ----------------------------------------------------------------------------- liveness

State = Literal["active", "connecting", "stale", "kept", "unknown"]


@dataclass
class Liveness:
    state: State
    detail: str

    @property
    def stale(self) -> bool:
        return self.state in ("stale", "kept")


def judge(record: TakeoverRecord, *, this_host: str, process_alive: bool | None,
          agent: Mapping[str, Any] | None, bridge_ready: bool | None) -> Liveness:
    """Liveness of a takeover.

    `process_alive`: whether the recorded `mockyard dev` process still runs (None: cannot be
    told from here: another machine). `agent`: the bridge server's connected agent (None: none
    or unreachable). `bridge_ready`: the bridge Pod is Ready (None: unknown)."""
    pid = f"pid {record.pid}"
    where = "this machine" if record.host == this_host else f"{record.user}@{record.host}"
    if record.kept and (process_alive is False or not agent):
        return Liveness("kept", f"left in place by `mockyard dev --keep` ({pid} on {where}, "
                                f"since {record.since()}); nothing serves it now")
    if process_alive is False:
        return Liveness("stale", f"{pid} on {where} (since {record.since()}) is no longer "
                                 "running")
    if bridge_ready is False:
        return Liveness("stale", f"its bridge pod {record.bridge} is not Ready ({pid} on "
                                 f"{where})")
    if process_alive is None and not agent:
        return Liveness("unknown", f"no agent is connected to its bridge ({pid} on {where}, "
                                   f"since {record.since()})")
    if not agent:
        return Liveness("connecting", f"{pid} on {where}, since {record.since()}; its agent "
                                      "is not connected right now (reconnecting?)")
    return Liveness("active", f"{pid} on {where}, since {record.since()}")


def stop_command(name: str, namespace: str, cluster: str | None, hub: str) -> str:
    cmd = f"mockyard dev {name}"
    if namespace != "default":
        cmd += f" -n {namespace}"
    if cluster and cluster != hub:
        cmd += f" --cluster {cluster}"
    return cmd + " --stop"


def status_line(namespace: str, name: str, live: Liveness, *, here: bool, stop: str) -> str:
    """The one line `mockyard status` and `mockyard dev --status` print."""
    who = f"{namespace}/{name}"
    if live.state == "active":
        source = "this laptop" if here else "another machine"
        return (f"{who} is served from {source} by mockyard dev ({live.detail}); the "
                f"environment depends on it while it runs; stop: `{stop}`")
    if live.state == "connecting":
        return (f"{who} is taken over by mockyard dev ({live.detail}); calls wait up to 15 s "
                f"for it; stop: `{stop}`")
    return f"{who} is taken over by mockyard dev, {live.detail}: stale: run `{stop}`"


def check_level(live: Liveness) -> Literal["warn", "fail"]:
    return "warn" if live.state in ("active", "connecting") else "fail"
