"""Live checks of fixes found by outside evaluators (docs/testing.md, "Rollouts in tests"):

* the time scale still applies to a cluster after `yard.cluster(k).unreachable()` (a pause
  longer than kubectl's 45 s watch health check);
* a mock claiming `prometheus-operated.monitoring.svc:9090` answers on 9090 in the hub and in a
  target (`hostnames: [host:port]`);
* `yard.app` keeps working after its Deployment is scaled 0 -> 1 (supervised port-forward).

Two clusters (a hub; a target with Argo Rollouts only), environment `$FIXES_LIVE_NAME` (default
`rollouts-fixes`). The project is written to a temporary folder and run by an inner pytest on
the cluster backend, as tests/live/test_live_rollouts_tools.py does.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from live_support import REPO, leftovers

from mockyard.cluster import Environment
from mockyard.cluster.rollout_verdict import write_verdict_mock

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

HERE = Path(__file__).parent
NAME = os.environ.get("FIXES_LIVE_NAME", "rollouts-fixes")
TOPOLOGY = """\
schema: 1
name: {name}
clusters:
  hub: {{profile: modern, roles: [hub]}}
  edge: {{profile: modern, roles: [target], components: [argo-rollouts]}}
images: [docker.io/library/python:3.12-alpine]
mounts: {{mocks: mocks}}
emulators: {{config: config, expose_to_targets: [analysis-verdict]}}
rollouts: {{time_scale: 0.01}}
hub_setup: [k8s/web.yaml]
app: {{name: web, namespace: web, service: web, port: 80, health: /}}
"""
WEB = """\
apiVersion: v1
kind: Namespace
metadata: {name: web}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: web}
spec:
  replicas: 1
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      terminationGracePeriodSeconds: 0
      containers:
        - name: web
          image: docker.io/library/python:3.12-alpine
          command: [python3, -m, http.server, "8000"]
          ports: [{containerPort: 8000}]
          readinessProbe: {tcpSocket: {port: 8000}, periodSeconds: 1}
---
apiVersion: v1
kind: Service
metadata: {name: web, namespace: web}
spec:
  selector: {app: web}
  ports: [{port: 80, targetPort: 8000}]
"""


def test_rollouts_fixes(tmp_path: Path) -> None:
    root = tmp_path
    (root / "config").mkdir()
    (root / "k8s").mkdir()
    (root / "k8s" / "web.yaml").write_text(WEB)
    mock = write_verdict_mock(root / "mocks")
    (mock / "mock.yaml").write_text((mock / "mock.yaml").read_text().replace(
        "hostnames: []", "hostnames: [prometheus-operated.monitoring.svc:9090]"))
    (root / "test_fixes_project.py").write_text((HERE / "rollouts_fixes_project.py").read_text())
    (root / "mockyard.yaml").write_text(TOPOLOGY.format(name=NAME))
    (root / "pytest.ini").write_text("[pytest]\n")
    env = Environment.load(root / "mockyard.yaml", workspace=REPO)
    env.down(purge=True)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rA", "-s",
             "--mockyard-backend", "cluster", "--mockyard-topology", "mockyard.yaml",
             "--mockyard-workspace", str(REPO), "--mockyard-keep", "test_fixes_project.py"],
            cwd=root, capture_output=True, text=True, timeout=2200)
        print(result.stdout[-12000:], result.stderr[-3000:])
        assert result.returncode == 0, "inner run failed"
    finally:
        env.down(purge=True)
    containers, network = leftovers(f"my-{NAME}-", f"mockyard-{NAME}")
    assert containers == [] and not network
