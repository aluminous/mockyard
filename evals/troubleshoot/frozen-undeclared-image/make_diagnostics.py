"""Writes the frozen diagnostics of evals/fixtures/billing-platform/diagnostics/.

No cluster can run here, so the files are built, not captured:

* `status.json`, `status.txt`, `doctor.txt`: Mockyard's own code renders them. The checks are
  the product's dataclasses (`Check`, `ClusterStatus`, `EnvironmentStatus`), the names of the
  probe checks come from `Environment.expected_checks()` for this topology, the failing
  `images` line from `mirror.Violation.message()`, the legacy cluster's `istio` warning from the
  Istio component's plan for linux/arm64, the hint from `status_hint()`, the text from
  `cli.output.print_status` / `print_checks`, and the inotify warning from `doctor`'s template.
  Machine-dependent values (IPs, versions, memory, paths) are plausible constants.
* `events.txt`, `describe-invoice-worker.txt`: kubectl's formats and the kubelet/containerd
  messages for a manifest the registry answers 404, written from upstream knowledge (not run).
* `emulators.log`: lines formatted by `mockyard.serve.logs.JsonFormatter`.

Run: `uv run python evals/troubleshoot/frozen-undeclared-image/make_diagnostics.py`
"""
# ruff: noqa: E501 - kubectl output is kept verbatim, one event per line

from __future__ import annotations

import contextlib
import io
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace

from mockyard.cli.output import print_checks, print_status
from mockyard.cluster.doctor import INOTIFY_INSTANCES_RECOMMENDED, INOTIFY_WATCHES_RECOMMENDED
from mockyard.cluster.environment import Environment
from mockyard.cluster.mirror import Violation, proxy_url
from mockyard.cluster.status import Check, ClusterStatus, EnvironmentStatus, status_hint
from mockyard.cluster.topology import load_topology
from mockyard.cluster.topology_check import _NoCommands
from mockyard.serve.logs import JsonFormatter

APP = Path(__file__).resolve().parents[2] / "fixtures" / "billing-platform"
OUT = APP / "diagnostics"
WORKER_IMAGE = "registry.corp.example/billing/invoice-worker:3.4.0"
WORKER_POD = "invoice-worker-6c8f9d7b54-q7xkp"
USER_DIR = "/Users/dana/src/billing-platform"
IPS = {"hub": "10.89.0.4", "east": "10.89.0.5", "west": "10.89.0.6"}


def environment() -> Environment:
    topo = load_topology(APP / "mockyard.yaml")
    tmp = Path(tempfile.mkdtemp(prefix="frozen-"))
    env = Environment(topo, workspace=tmp, runner=_NoCommands(), cache_dir=tmp / "cache")
    env.emulator_build = lambda: SimpleNamespace(name="localhost/mockyard/emulators:built")
    env.jenkins_build = lambda: SimpleNamespace(name="localhost/mockyard/jenkins:built")
    env._node_platform = "linux/arm64"
    return env


def probe_detail(spec: str) -> str:
    # Targets resolve the hub node and every exposed hostname to the hub node's address.
    return IPS["hub"] if spec.startswith("dns:") else "connected"


def status(env: Environment) -> EnvironmentStatus:
    st = EnvironmentStatus(name=env.name, exists=True, network=env.network, network_exists=True)
    for key, h in env.clusters.items():
        cs = ClusterStatus(key, h.name, h.node_name, list(h.roles), "running", True, True,
                           IPS[key])
        cs.checks += [Check(s, "ok", probe_detail(s)) for s in env.expected_checks(h)]
        cs.checks.append(Check("registry", "ok", f"{proxy_url(env.name)} reachable"))
        if h.is_hub:
            v = Violation(node=h.node_name, image=WORKER_IMAGE, pod=f"billing/{WORKER_POD}")
            cs.checks.append(Check("images", "fail", v.message()))
        else:
            cs.checks.append(Check("images", "ok", "no undeclared image requests"))
        cs.checks.append(Check("egress", "ok", "report: no attempts to outside the environment"))
        istio = env._istio_check(h)
        if istio is not None:
            cs.checks.append(istio)
        st.clusters.append(cs)
    kc = env.topology.kubeconfigs[0]
    st.wiring.append(Check(f"kubeconfig-secret {kc.namespace}/{kc.secret}", "ok", "present"))
    st.wiring += [Check("emulators", "ok", "healthy"), Check("emulator mocks", "ok", "healthy")]
    for spec in env.effective_exposes():
        st.wiring.append(Check(f"expose {spec.namespace}/{spec.name}", "ok",
                               f"{spec.namespace}/{spec.alias_name} -> {spec.service}:{spec.port}"))
    st.hint = status_hint(st)
    return st


def doctor_checks() -> list[Check]:
    watches, instances = 76494, 128
    return [
        Check("topology", "ok", "mockyard.yaml is valid (summary: `mockyard topology check`)"),
        Check("runtime", "ok", "podman client 5.8.1, server 5.8.1"),
        Check("memory", "ok", "4412 MiB available of 10240 MiB (environment is up)"),
        Check("inotify", "warn",
              f"max_user_watches={watches}, max_user_instances={instances}; Kind recommends "
              f"{INOTIFY_WATCHES_RECOMMENDED}/{INOTIFY_INSTANCES_RECOMMENDED} (3 clusters with "
              "Rollouts ran fine at 76494)"),
        Check("workspace-shared", "ok", f"{USER_DIR} is visible inside the Podman VM"),
        Check("runtime-socket", "ok",
              "/run/podman/podman.sock (mounted into the registry proxy for local images)"),
        Check("local image localhost/billing-api:dev", "ok",
              "in the podman store; served as registry.corp.example/billing/billing-api:2.8.0"),
        Check("kubectl", "ok", "v1.34.1"),
        Check("helm", "ok", "v3.19.0+g3d8990f"),
        Check("kind 0.31.0", "ok", f"{USER_DIR}/.tools/bin/kind-v0.31.0 (sha256 verified)"),
        Check("kind 0.17.0", "ok", f"{USER_DIR}/.tools/bin/kind-v0.17.0 (sha256 verified)"),
        Check("curl", "ok", "curl 8.7.1, TLS SecureTransport/LibreSSL; trust: macOS keychain"),
        Check("tls", "ok", "skipped"),
    ]


EVENTS = f"""$ mockyard kubectl hub -- get events -n billing
LAST SEEN   TYPE      REASON              OBJECT                                 MESSAGE
14m         Warning   FailedScheduling    pod/postgres-5f7d8c9b6d-mz4tn          0/1 nodes are available: 1 node(s) had untolerated taint {{node.kubernetes.io/not-ready: }}. preemption: 0/1 nodes are available: 1 Preemption is not helpful for scheduling.
14m         Warning   FailedScheduling    pod/billing-api-7b9c5d8f4-hx2lw        0/1 nodes are available: 1 node(s) had untolerated taint {{node.kubernetes.io/not-ready: }}. preemption: 0/1 nodes are available: 1 Preemption is not helpful for scheduling.
13m         Normal    Scheduled           pod/postgres-5f7d8c9b6d-mz4tn          Successfully assigned billing/postgres-5f7d8c9b6d-mz4tn to my-billing-e2e-hub-control-plane
13m         Normal    Pulling             pod/postgres-5f7d8c9b6d-mz4tn          Pulling image "docker.io/library/postgres:16.4"
13m         Normal    Pulled              pod/postgres-5f7d8c9b6d-mz4tn          Successfully pulled image "docker.io/library/postgres:16.4" in 4.212s (4.212s including waiting). Image size: 158311946 bytes.
13m         Normal    Created             pod/postgres-5f7d8c9b6d-mz4tn          Created container: postgres
13m         Normal    Started             pod/postgres-5f7d8c9b6d-mz4tn          Started container postgres
13m         Normal    Scheduled           pod/billing-api-7b9c5d8f4-hx2lw        Successfully assigned billing/billing-api-7b9c5d8f4-hx2lw to my-billing-e2e-hub-control-plane
13m         Normal    Pulling             pod/billing-api-7b9c5d8f4-hx2lw        Pulling image "registry.corp.example/billing/billing-api:2.8.0"
13m         Normal    Pulled              pod/billing-api-7b9c5d8f4-hx2lw        Successfully pulled image "registry.corp.example/billing/billing-api:2.8.0" in 2.031s (2.031s including waiting). Image size: 214873102 bytes.
13m         Normal    Created             pod/billing-api-7b9c5d8f4-hx2lw        Created container: api
13m         Normal    Started             pod/billing-api-7b9c5d8f4-hx2lw        Started container api
12m         Normal    Scheduled           pod/{WORKER_POD}    Successfully assigned billing/{WORKER_POD} to my-billing-e2e-hub-control-plane
10m         Normal    Pulling             pod/{WORKER_POD}    Pulling image "{WORKER_IMAGE}"
10m         Warning   Failed              pod/{WORKER_POD}    Failed to pull image "{WORKER_IMAGE}": rpc error: code = NotFound desc = failed to pull and unpack image "{WORKER_IMAGE}": failed to resolve reference "{WORKER_IMAGE}": {WORKER_IMAGE}: not found
10m         Warning   Failed              pod/{WORKER_POD}    Error: ErrImagePull
2m14s       Normal    BackOff             pod/{WORKER_POD}    Back-off pulling image "{WORKER_IMAGE}"
2m14s       Warning   Failed              pod/{WORKER_POD}    Error: ImagePullBackOff
12m         Normal    SuccessfulCreate    replicaset/invoice-worker-6c8f9d7b54   Created pod: {WORKER_POD}
12m         Normal    ScalingReplicaSet   deployment/invoice-worker              Scaled up replica set invoice-worker-6c8f9d7b54 from 0 to 1
"""

DESCRIBE = f"""$ mockyard kubectl hub -- describe pod -n billing {WORKER_POD}
Name:             {WORKER_POD}
Namespace:        billing
Priority:         0
Service Account:  default
Node:             my-billing-e2e-hub-control-plane/{IPS["hub"]}
Start Time:       Sat, 14 Nov 2026 09:41:07 +0100
Labels:           app=invoice-worker
                  pod-template-hash=6c8f9d7b54
Annotations:      <none>
Status:           Pending
IP:               10.100.0.14
IPs:
  IP:           10.100.0.14
Controlled By:  ReplicaSet/invoice-worker-6c8f9d7b54
Containers:
  worker:
    Container ID:
    Image:         {WORKER_IMAGE}
    Image ID:
    Port:          <none>
    Host Port:     <none>
    Args:
      --queue
      invoices
      --concurrency
      2
    State:          Waiting
      Reason:       ImagePullBackOff
    Ready:          False
    Restart Count:  0
    Environment:
      DATABASE_URL:  postgresql://billing:billing-e2e@postgres.billing.svc:5432/billing
      LEDGER_URL:    http://ledger
    Mounts:
      /var/run/secrets/kubernetes.io/serviceaccount from kube-api-access-7m2dq (ro)
Conditions:
  Type                        Status
  PodReadyToStartContainers   True
  Initialized                 True
  Ready                       False
  ContainersReady             False
  PodScheduled                True
Volumes:
  kube-api-access-7m2dq:
    Type:                    Projected (a volume that contains injected data from multiple sources)
    TokenExpirationSeconds:  3607
    ConfigMapName:           kube-root-ca.crt
    ConfigMapOptional:       <nil>
    DownwardAPI:             true
QoS Class:                   BestEffort
Node-Selectors:              <none>
Tolerations:                 node.kubernetes.io/not-ready:NoExecute op=Exists for 300s
                             node.kubernetes.io/unreachable:NoExecute op=Exists for 300s
Events:
  Type     Reason     Age                  From               Message
  ----     ------     ----                 ----               -------
  Normal   Scheduled  12m                  default-scheduler  Successfully assigned billing/{WORKER_POD} to my-billing-e2e-hub-control-plane
  Normal   Pulling    10m (x4 over 12m)    kubelet            Pulling image "{WORKER_IMAGE}"
  Warning  Failed     10m (x4 over 12m)    kubelet            Failed to pull image "{WORKER_IMAGE}": rpc error: code = NotFound desc = failed to pull and unpack image "{WORKER_IMAGE}": failed to resolve reference "{WORKER_IMAGE}": {WORKER_IMAGE}: not found
  Warning  Failed     10m (x4 over 12m)    kubelet            Error: ErrImagePull
  Normal   BackOff    2m14s (x43 over 12m) kubelet            Back-off pulling image "{WORKER_IMAGE}"
  Warning  Failed     2m14s (x43 over 12m) kubelet            Error: ImagePullBackOff
"""


def emulator_log() -> str:
    lines = []
    entries = [
        ("control", "mockyard.serve.supervisor", "listening",
         {"listener": "control", "url": "http://0.0.0.0:7300"}),
        ("mocks", "mockyard.serve.supervisor", "listening",
         {"listener": "mocks", "url": "http://0.0.0.0:7302"}),
        ("mocks", "mockyard.serve.endpoint", "registered with control",
         {"control": "http://127.0.0.1:7300"}),
        ("control", "mockyard.serve.control", "component registered",
         {"component_name": "mocks"}),
    ]
    for i, (process, logger, msg, extra) in enumerate(entries):
        rec = logging.LogRecord(logger, logging.INFO, __file__, 0, msg, None, None)
        rec.created, rec.msecs = 1794645660.0 + i * 0.4, (i * 400) % 1000
        for k, v in extra.items():
            setattr(rec, k, v)
        lines.append(JsonFormatter(process).format(rec))
    head = ("$ mockyard kubectl hub -- -n mockyard-system logs deploy/emulators --all-containers "
            "--tail=20")
    return head + "\n" + "\n".join(lines) + "\n"


def main() -> None:
    env = environment()
    st = status(env)
    OUT.mkdir(exist_ok=True)
    (OUT / "status.json").write_text(json.dumps(st.to_dict(), indent=2, default=str) + "\n")
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        print_status(st)
    (OUT / "status.txt").write_text("$ mockyard status\n" + text.getvalue() + "$ echo $?\n1\n")
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        print_checks(doctor_checks())
    (OUT / "doctor.txt").write_text("$ mockyard doctor --no-network\n" + text.getvalue())
    (OUT / "events.txt").write_text(EVENTS)
    (OUT / f"describe-{WORKER_POD}.txt").write_text(DESCRIBE)
    (OUT / "emulators.log").write_text(emulator_log())
    for p in sorted(OUT.iterdir()):
        print(p)


if __name__ == "__main__":
    main()
