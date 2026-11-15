"""Kubernetes objects for the real Jenkins in the hub (the `jenkins` component).

One Deployment `mockyard-jenkins/jenkins` (Recreate, one replica) from the image the fetch recipe
builds (stock `jenkins/jenkins` LTS plus one layer of pinned plugins), with:

* no setup wizard, no update-center or tool-metadata downloads, no authentication (test
  environment only), CSRF protection on (the client handles crumbs);
* pinned JVM flags (`-Xmx768m`) under a 2 GiB memory limit (1.5 GiB was OOM-killed);
* an emptyDir `JENKINS_HOME`: every pod start is a clean Jenkins;
* an `init.groovy.d` script (ConfigMap) setting executors, the built-in node's labels, a zero
  quiet period and the root URL (it runs on every Jenkins start, so a restart keeps them);
* an init container that waits until every hostname Jenkins needs (GHES, project mocks)
  resolves, because the JVM caches failed lookups (the main container also disables the
  negative cache);
* readiness on `/api/json` (503 while Jenkins is starting);
* Service `jenkins` (port 80 and 8080) and CoreDNS aliases (`jenkins` plus configured names).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL

NAMESPACE = "mockyard-jenkins"
"""Not `jenkins`: a namespace of that name makes the bare name `jenkins` unresolvable in other
namespaces (the search expansion `jenkins.svc.cluster.local` answers NODATA for a namespace)."""
DEPLOYMENT = "jenkins"
SERVICE = "jenkins"
PORT = 8080
HOME = "/var/jenkins_home"
LABELS = {MANAGED_BY_LABEL: MANAGED_BY, "app.kubernetes.io/name": "jenkins"}
INIT_CONFIGMAP = "jenkins-init"
READINESS_PATH = "/api/json?tree=mode"

JVM_FLAGS = (
    "-Djenkins.install.runSetupWizard=false",
    "-Dhudson.model.UpdateCenter.never=true",
    "-Dhudson.model.DownloadService$Downloadable.defaultInterval=9223372036854775807",
    "-Dsun.net.inetaddr.ttl=10",
    "-Dsun.net.inetaddr.negative.ttl=0",
    "-Djava.awt.headless=true",
    "-Xss512k",
)


def service_fqdn(namespace: str = NAMESPACE) -> str:
    return f"{SERVICE}.{namespace}.svc.cluster.local"


@dataclass(frozen=True)
class JenkinsPlan:
    """Everything the manifests depend on (computed by the environment)."""

    image: str
    hostnames: tuple[str, ...] = ("jenkins",)
    """In-cluster names of the Service: `jenkins` first, then production-like names."""
    wait_for: tuple[str, ...] = ()
    """Hostnames that must resolve before Jenkins starts (GHES, mocks)."""
    namespace: str = NAMESPACE
    executors: int = 2
    heap: str = "768m"
    memory_limit: str = "2Gi"
    memory_request: str = "1Gi"
    plugins: tuple[str, ...] = field(default_factory=tuple)
    """Pinned plugin short names the image carries (for health checks)."""
    labels: tuple[str, ...] = ()
    """Labels of the built-in node (`node('jenkins-slave')` then runs there)."""

    @property
    def url(self) -> str:
        """Jenkins's root URL as configured (the production-like name if there is one)."""
        host = next((h for h in self.hostnames if "." in h), self.hostnames[0])
        return f"http://{host}/"

    @property
    def java_opts(self) -> str:
        return " ".join([*JVM_FLAGS, "-Xms256m", f"-Xmx{self.heap}"])


def init_script(plan: JenkinsPlan) -> str:
    return f"""\
// Written by Mockyard (jenkins component): test environment, no authentication.
import hudson.security.AuthorizationStrategy
import hudson.security.SecurityRealm
import jenkins.model.Jenkins
import jenkins.model.JenkinsLocationConfiguration

def j = Jenkins.get()
j.setSecurityRealm(SecurityRealm.NO_AUTHENTICATION)
j.setAuthorizationStrategy(AuthorizationStrategy.UNSECURED)
j.setNumExecutors({int(plan.executors)})
// Labels of the built-in node (topology jenkins.labels), set on every start.
j.setLabelString('{" ".join(plan.labels)}')
j.setQuietPeriod(0)
j.save()
def loc = JenkinsLocationConfiguration.get()
loc.setUrl('{plan.url}')
loc.save()
println('mockyard: Jenkins configured')
"""


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def wait_script(hostnames: Sequence[str], timeout: int = 300) -> str:
    """Shell for the init container: each name must resolve 3 times in a row."""
    names = " ".join(hostnames)
    return f"""\
set -u
deadline=$(( $(date +%s) + {timeout} ))
for h in {names}; do
  ok=0
  until [ "$ok" -ge 3 ]; do
    if getent hosts "$h" >/dev/null; then ok=$((ok + 1)); else ok=0; fi
    if [ "$(date +%s)" -gt "$deadline" ]; then echo "mockyard: $h does not resolve"; exit 1; fi
    sleep 1
  done
  echo "mockyard: $h resolves: $(getent hosts "$h")"
done
"""


def manifests(plan: JenkinsPlan) -> list[dict[str, Any]]:
    ns = plan.namespace
    meta = {"namespace": ns, "labels": dict(LABELS)}
    probe = {"httpGet": {"path": READINESS_PATH, "port": PORT}}
    container: dict[str, Any] = {
        "name": "jenkins",
        "image": plan.image,
        "imagePullPolicy": "IfNotPresent",
        "env": [
            {"name": "JAVA_OPTS", "value": plan.java_opts},
            {"name": "JENKINS_HOME", "value": HOME},
        ],
        "ports": [{"name": "http", "containerPort": PORT}],
        "startupProbe": {**probe, "periodSeconds": 2, "failureThreshold": 300},
        "readinessProbe": {**probe, "periodSeconds": 3, "failureThreshold": 3},
        "resources": {
            "requests": {"cpu": "100m", "memory": plan.memory_request},
            "limits": {"memory": plan.memory_limit},
        },
        "volumeMounts": [
            {"name": "home", "mountPath": HOME},
            {"name": "init", "mountPath": f"{HOME}/init.groovy.d", "readOnly": True},
        ],
    }
    pod: dict[str, Any] = {
        "terminationGracePeriodSeconds": 10,
        "securityContext": {"fsGroup": 1000, "runAsUser": 1000},
        "containers": [container],
        "volumes": [
            {"name": "home", "emptyDir": {}},
            {"name": "init", "configMap": {"name": INIT_CONFIGMAP}},
        ],
    }
    if plan.wait_for:
        pod["initContainers"] = [{
            "name": "wait-for-names",
            "image": plan.image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["sh", "-c", wait_script(plan.wait_for)],
            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}},
        }]
    return [
        {"apiVersion": "v1", "kind": "Namespace",
         "metadata": {"name": ns, "labels": {MANAGED_BY_LABEL: MANAGED_BY}}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": INIT_CONFIGMAP, **meta},
         "data": {"mockyard.groovy": init_script(plan)}},
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": DEPLOYMENT, **meta},
            "spec": {
                "replicas": 1,
                "strategy": {"type": "Recreate"},
                "selector": {"matchLabels": dict(LABELS)},
                "template": {
                    "metadata": {
                        "labels": dict(LABELS),
                        # A changed init script (executors, URL) rolls the pod.
                        "annotations": {"mockyard.io/init-hash": _hash(init_script(plan))},
                    },
                    "spec": pod,
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": SERVICE, **meta},
            "spec": {
                "selector": dict(LABELS),
                "ports": [
                    {"name": "http", "port": 80, "targetPort": PORT},
                    {"name": "native", "port": PORT, "targetPort": PORT},
                ],
            },
        },
    ]
