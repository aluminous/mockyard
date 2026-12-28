"""Jenkins agents as pods (the topology's `jenkins.agents`; docs/jenkins.md, "Agents").

Each agent node is a permanent Jenkins node with an inbound (WebSocket) launcher and one
Deployment `mockyard-jenkins/jenkins-agent-<node>` (one replica) running the project's own
image. Nothing Jenkins-specific is needed in that image:

* an init container from the **Jenkins image itself** (already pinned, built and served to the
  hub) copies its Java runtime (`/opt/java/openjdk`, 87 MB) and the remoting jar out of its
  `jenkins.war` (`WEB-INF/lib/remoting-*.jar`, the same file the controller serves as
  `/jnlpJars/agent.jar`, so the versions always match) into an emptyDir, and writes the
  launcher;
* the project's container runs `sh /mockyard-agent/launch.sh`: it records the tools it finds,
  picks a Java (the injected one; the image's own Java 17+ when the injected glibc build does
  not run, e.g. on Alpine), then runs `agent.jar -webSocket` in a loop. WebSocket needs no
  TCP agent port and goes through the Service's HTTP port; it works with security on;
* the node's inbound secret (an HMAC of the node name under the controller's key, which lives
  in its emptyDir `JENKINS_HOME`) is read from Jenkins after it starts and written to the
  Secret `jenkins-agents`; each pod mounts its own key. The pod template carries a hash of
  the secret, so a new controller pod (a new key) rolls the agents with the new secret.

With the environment CA (docs/tls.md) the init container adds it to the injected Java's
`cacerts`, and the launcher gives the agent, so every build step, the CA variables of curl,
git, Python and Node: the image's own CA list plus `ca-bundle.pem`.

The nodes themselves are created and re-asserted by Mockyard's settings script after
Configuration as Code (every start, reset and `wire`): see `NODES_GROOVY`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL

REMOTE_FS = "/home/jenkins/agent"
RUNTIME_DIR = "/mockyard-agent"
SECRET_DIR = "/run/mockyard-agent"
SECRET = "jenkins-agents"
CA_DIR = "/etc/mockyard-ca"
"""ConfigMap `mockyard-ca` (`ca.pem`, `ca-bundle.pem`; docs/tls.md) in the Jenkins pods."""
CA_CONFIGMAP = "mockyard-ca"
DEPLOYMENT_PREFIX = "jenkins-agent-"
APP = "jenkins-agent"
AGENT_LABEL = "mockyard.io/jenkins-agent"
NODE_LABEL = "mockyard.io/jenkins-node"
MARK = "Mockyard agent"
"""Node descriptions start with this: how the settings script tells its nodes apart from the
ones a project's Configuration as Code declares."""
TOOLS = ("git", "bash", "curl", "python3", "make", "mvn", "node", "npm", "docker", "java")
"""What the launcher looks for (reported by `status`; `git` is the one checkout needs)."""
AGENT_JAVA_OPTS = "-Xmx256m -XX:+UseSerialGC -XX:TieredStopAtLevel=1"
DEFAULT_RESOURCES: dict[str, dict[str, str]] = {
    "requests": {"cpu": "50m", "memory": "256Mi"}, "limits": {"memory": "1Gi"}}


@dataclass(frozen=True)
class AgentPlan:
    """One `jenkins.agents` entry as deployed."""

    name: str
    image: str
    nodes: tuple[str, ...]
    labels: tuple[str, ...] = ()
    executors: int = 2
    mode: str = "normal"
    env: tuple[tuple[str, str], ...] = ()
    resources: dict[str, dict[str, str]] = field(default_factory=dict, hash=False,
                                                 compare=False)
    replicas: int = 1
    """The topology's replica count (node names depend on it)."""

    def node_spec(self, node: str) -> dict[str, Any]:
        return {"node": node, "agent": self.name, "labels": " ".join(self.labels),
                "executors": self.executors, "mode": self.mode}

    def node_names(self, replicas: int) -> list[str]:
        """Node names for `replicas` pods (as `JenkinsAgentSpec.node_names`)."""
        if self.replicas == 1:
            return [self.name if i == 1 else f"{self.name}-{i}" for i in range(1, replicas + 1)]
        return [f"{self.name}-{i}" for i in range(1, replicas + 1)]

    def scaled(self, replicas: int) -> AgentPlan:
        from dataclasses import replace

        return replace(self, nodes=tuple(self.node_names(replicas)))


def node_specs(agents: Sequence[AgentPlan]) -> list[dict[str, Any]]:
    return [a.node_spec(n) for a in agents for n in a.nodes]


def deployment_name(node: str) -> str:
    return f"{DEPLOYMENT_PREFIX}{node}"


# -- Groovy: create / re-assert the nodes (settings script and script console) ----------------
NODES_GROOVY = """\
// Mockyard's agent nodes: create missing ones, replace changed ones, remove Mockyard nodes
// that are no longer wanted; nodes the project's CasC declares are left alone (unless one has
// the name of a Mockyard agent: Mockyard's definition replaces it). `restore` brings every
// one of them back online (temporarily-offline cleared).
def mockyardAgents = { List specs, boolean restore ->
    def jj = jenkins.model.Jenkins.get()
    def mark = 'MARK'
    def out = [created: [], updated: [], removed: [], replaced: [], project: []]
    def want = specs.collectEntries { [(it.node as String): it] }
    jj.nodes.findAll { (it.nodeDescription ?: '').startsWith(mark) &&
                       !want.containsKey(it.nodeName) }.each {
        jj.removeNode(it); out.removed << it.nodeName
    }
    specs.each { s ->
        def name = s.node as String
        def cur = jj.getNode(name)
        def desc = "${mark}: ${s.agent} (pod jenkins-agent-${name})".toString()
        def mode = s.mode == 'exclusive' ? hudson.model.Node.Mode.EXCLUSIVE :
            hudson.model.Node.Mode.NORMAL
        def same = cur instanceof hudson.slaves.DumbSlave && cur.nodeDescription == desc &&
            cur.numExecutors == (s.executors as int) && (cur.labelString ?: '') == s.labels &&
            cur.mode == mode && cur.remoteFS == 'REMOTE_FS' &&
            cur.launcher instanceof hudson.slaves.JNLPLauncher && cur.launcher.webSocket
        if (!same) {
            if (cur != null && !(cur.nodeDescription ?: '').startsWith(mark)) {
                out.replaced << name
            }
            def launcher = new hudson.slaves.JNLPLauncher(false)
            launcher.webSocket = true
            def n = new hudson.slaves.DumbSlave(name, 'REMOTE_FS', launcher)
            n.nodeDescription = desc
            n.numExecutors = s.executors as int
            n.labelString = s.labels as String
            n.mode = mode
            n.retentionStrategy = new hudson.slaves.RetentionStrategy.Always()
            jj.addNode(n)
            (cur == null ? out.created : out.updated) << name
        }
        if (restore) {
            def c = jj.getComputer(name)
            if (c != null && c.temporarilyOffline) { c.setTemporarilyOffline(false, null) }
        }
    }
    out.project = jj.nodes.findAll { !(it.nodeDescription ?: '').startsWith(mark) }
        .collect { it.nodeName }
    out
}
""".replace("'MARK'", f"'{MARK}'").replace("REMOTE_FS", REMOTE_FS)


# -- shell: the init container and the launcher ------------------------------------------------
def launcher_script() -> str:
    """`launch.sh`, run by the project's image with its own `sh` (POSIX sh, busybox too)."""
    tools = " ".join(TOOLS)
    return f"""\
# Written by Mockyard (docs/jenkins.md, Agents): runs the Jenkins agent in this image.
d={RUNTIME_DIR}
node="$MOCKYARD_AGENT_NODE"
found=""; missing=""
for t in {tools}; do
  if command -v "$t" >/dev/null 2>&1; then found="$found $t"; else missing="$missing $t"; fi
done
java="$d/java/bin/java"
if "$java" -version >/dev/null 2>&1; then
  jsrc=injected
elif command -v java >/dev/null 2>&1 && \\
    java -version 2>&1 | grep -Eq 'version "(1[7-9]|[2-9][0-9])'; then
  java=java; jsrc=image
else
  why=$("$java" -version 2>&1 | head -n 1)
  printf 'java=none\\nuser=%s\\nfound=%s\\nmissing=%s\\n' "$(id -u)" "$found" "$missing" \\
    > "$d/tools"
  echo "mockyard-agent: $node cannot start: the Java runtime Mockyard injects (a glibc build)" \\
    "does not run in this image ($why), and the image has no Java 17+ of its own. Use a" \\
    "glibc-based image (Debian, Ubuntu, UBI, ...) or install Java 17+ in it (Alpine:" \\
    "apk add openjdk17-jre-headless)" >&2
  exit 1
fi
printf 'java=%s\\nuser=%s\\nfound=%s\\nmissing=%s\\n' "$jsrc" "$(id -u)" "$found" "$missing" \\
  > "$d/tools"
echo "mockyard-agent: node $node, java $jsrc, uid $(id -u), tools:$found; missing:$missing"
case " $missing " in *" git "*)
  echo "mockyard-agent: WARNING: no git in this image: checkout scm and git steps fail" >&2;;
esac
trust=""
if [ -r "{CA_DIR}/ca.pem" ]; then  # the environment CA, on top of what the image trusts
  for f in "{CA_DIR}/ca-bundle.pem" "${{SSL_CERT_FILE:-}}" "${{REQUESTS_CA_BUNDLE:-}}" \\
      "${{CURL_CA_BUNDLE:-}}" "${{GIT_SSL_CAINFO:-}}" /etc/ssl/certs/ca-certificates.crt \\
      /etc/pki/tls/certs/ca-bundle.crt; do
    if [ -f "$f" ] && [ -r "$f" ]; then cat "$f"; echo; fi
  done > "$d/ca-bundle.pem"
  for f in "{CA_DIR}/ca.pem" "${{NODE_EXTRA_CA_CERTS:-}}"; do
    if [ -f "$f" ] && [ -r "$f" ]; then cat "$f"; echo; fi
  done > "$d/ca-extra.pem"
  export SSL_CERT_FILE="$d/ca-bundle.pem" REQUESTS_CA_BUNDLE="$d/ca-bundle.pem" \\
    CURL_CA_BUNDLE="$d/ca-bundle.pem" GIT_SSL_CAINFO="$d/ca-bundle.pem" \\
    NODE_EXTRA_CA_CERTS="$d/ca-extra.pem"
  trust="-Djavax.net.ssl.trustStore=$d/java/lib/security/cacerts"
  trust="$trust -Djavax.net.ssl.trustStorePassword=changeit"
fi
while :; do
  "$java" $MOCKYARD_AGENT_JAVA_OPTS $trust -jar "$d/agent.jar" -webSocket \\
    -url "$MOCKYARD_AGENT_URL" -name "$node" -secret "@{SECRET_DIR}/secret" \\
    -workDir "{REMOTE_FS}" -noReconnect
  echo "mockyard-agent: the agent exited ($?); reconnecting in 3s"
  sleep 3
done
"""


def import_ca(store: str) -> str:
    """Shell (the Jenkins image): the environment CA into a copy of the JDK's `cacerts`."""
    return (f"chmod u+w {store}; /opt/java/openjdk/bin/keytool -importcert -noprompt "
            f"-storepass changeit -alias mockyard-ca -file {CA_DIR}/ca.pem -keystore {store}")


def runtime_script() -> str:
    """The init container (the Jenkins image): Java runtime, agent.jar, launcher."""
    return f"""\
set -eu
d={RUNTIME_DIR}
rm -rf "$d/java" "$d/WEB-INF"
cp -R /opt/java/openjdk "$d/java"
if [ -r "{CA_DIR}/ca.pem" ]; then
  {import_ca('"$d/java/lib/security/cacerts"')}
fi
war=/usr/share/jenkins/jenkins.war
jar=$(/opt/java/openjdk/bin/jar tf "$war" | grep '^WEB-INF/lib/remoting-.*\\.jar$')
cd "$d"
/opt/java/openjdk/bin/jar xf "$war" "$jar"
mv "$jar" agent.jar
rm -rf WEB-INF
cat > launch.sh <<'MOCKYARD_EOF'
{launcher_script()}MOCKYARD_EOF
chmod -R a+rX java agent.jar launch.sh
echo "mockyard-agent: runtime ready: $(basename "$jar"), $(du -sm java | cut -f1) MB Java"
"""


def _hash(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def manifests(agents: Sequence[AgentPlan], secrets: Mapping[str, str], *, namespace: str,
              jenkins_image: str, url: str, ca: str = "") -> list[dict[str, Any]]:
    """The Secret with every node's inbound secret and one Deployment per node. `ca`: the
    environment CA's fingerprint (its ConfigMap is mounted; another CA rolls the pods)."""
    meta = {"namespace": namespace, "labels": {MANAGED_BY_LABEL: MANAGED_BY,
                                               "app.kubernetes.io/name": APP}}
    out: list[dict[str, Any]] = [{
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": SECRET, **meta},
        "stringData": {n: secrets.get(n, "") for a in agents for n in a.nodes}}]
    init = runtime_script()
    ca_mounts = [{"name": "ca", "mountPath": CA_DIR, "readOnly": True}] if ca else []
    ca_volumes = [{"name": "ca", "configMap": {"name": CA_CONFIGMAP}}] if ca else []
    for a in agents:
        resources = {k: dict(v) for k, v in DEFAULT_RESOURCES.items()}
        for k, v in a.resources.items():
            resources.setdefault(k, {}).update(v)
        for node in a.nodes:
            labels = {MANAGED_BY_LABEL: MANAGED_BY, "app.kubernetes.io/name": APP,
                      AGENT_LABEL: a.name, NODE_LABEL: node}
            env = [{"name": "MOCKYARD_AGENT_NODE", "value": node},
                   {"name": "MOCKYARD_AGENT_URL", "value": url},
                   {"name": "MOCKYARD_AGENT_JAVA_OPTS", "value": AGENT_JAVA_OPTS},
                   *({"name": k, "value": v} for k, v in a.env)]
            pod = {
                "terminationGracePeriodSeconds": 5,
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "initContainers": [{
                    "name": "runtime", "image": jenkins_image, "imagePullPolicy": "IfNotPresent",
                    "command": ["sh", "-c", init],
                    "volumeMounts": [{"name": "runtime", "mountPath": RUNTIME_DIR}, *ca_mounts],
                    "resources": {"requests": {"cpu": "10m", "memory": "64Mi"}},
                }],
                "containers": [{
                    # Always: a pod started after `podman build` runs the new build (the
                    # registry proxy answers from the store or the cache, never upstream).
                    "name": "agent", "image": a.image, "imagePullPolicy": "Always",
                    "command": ["sh", f"{RUNTIME_DIR}/launch.sh"],
                    "workingDir": REMOTE_FS,
                    "env": env,
                    "resources": resources,
                    "volumeMounts": [
                        {"name": "runtime", "mountPath": RUNTIME_DIR},
                        {"name": "work", "mountPath": REMOTE_FS},
                        {"name": "secret", "mountPath": SECRET_DIR, "readOnly": True},
                        *ca_mounts,
                    ],
                }],
                "volumes": [
                    {"name": "runtime", "emptyDir": {}},
                    {"name": "work", "emptyDir": {}},
                    {"name": "secret", "secret": {"secretName": SECRET, "defaultMode": 0o444,
                                                  "items": [{"key": node, "path": "secret"}]}},
                    *ca_volumes,
                ],
            }
            rolls = _hash(secrets.get(node, ""), init, jenkins_image, url, ca)
            out.append({
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": deployment_name(node), "namespace": namespace,
                             "labels": labels},
                "spec": {
                    "replicas": 1,
                    "strategy": {"type": "Recreate"},
                    "selector": {"matchLabels": {AGENT_LABEL: a.name, NODE_LABEL: node}},
                    "template": {"metadata": {"labels": labels,
                                              "annotations": {"mockyard.io/agent-hash": rolls}},
                                 "spec": pod},
                },
            })
    return out


# -- script-console scripts (mockyard.jenkins.scripts conventions) -----------------------------
def sync_script(specs: Sequence[Mapping[str, Any]], *, restore: bool = True) -> str:
    """Create / re-assert the nodes (`NODES_GROOVY`), then every node's inbound secret."""
    from mockyard.jenkins.scripts import render

    body = NODES_GROOVY + """
def asSystem = hudson.security.ACL.as2(hudson.security.ACL.SYSTEM2)
try {
    def r = mockyardAgents(args.specs, args.restore as boolean)
    r.secrets = args.specs.collectEntries { s ->
        def c = Jenkins.get().getComputer(s.node as String)
        [(s.node): c?.jnlpMac ?: '']
    }
    emit(r)
} finally { asSystem.close() }
"""
    return render("agents-sync", body, {"specs": list(specs), "restore": restore})


def offline_script(nodes: Sequence[str], offline: bool, reason: str = "") -> str:
    """Temporarily offline (Jenkins-side "Mark this node temporarily offline"), or back."""
    from mockyard.jenkins.scripts import render

    body = """
def out = [:]
args.nodes.each { n ->
    def c = Jenkins.get().getComputer(n as String)
    if (c == null) { throw new IllegalArgumentException("no Jenkins node ${n}") }
    c.setTemporarilyOffline(args.offline as boolean,
        args.offline ? new hudson.slaves.OfflineCause.ByCLI(args.reason as String) : null)
    out[n] = c.temporarilyOffline
}
emit(out)
"""
    return render("agent-offline", body, {"nodes": list(nodes), "offline": offline,
                                          "reason": reason})


def disconnect_script(nodes: Sequence[str], reason: str = "") -> str:
    """The controller closes the agent's channel (the agent reconnects by itself)."""
    from mockyard.jenkins.scripts import render

    body = """
def out = [:]
args.nodes.each { n ->
    def c = Jenkins.get().getComputer(n as String)
    if (c == null) { throw new IllegalArgumentException("no Jenkins node ${n}") }
    c.disconnect(new hudson.slaves.OfflineCause.ByCLI(args.reason as String))
    out[n] = true
}
emit(out)
"""
    return render("agent-disconnect", body, {"nodes": list(nodes), "reason": reason})


COMPUTER_TREE = ("computer[displayName,description,offline,temporarilyOffline,"
                 "offlineCauseReason,numExecutors,idle,assignedLabels[name]]")


@dataclass(frozen=True)
class NodeState:
    """A Jenkins node as `/computer/api/json` shows it."""

    name: str
    online: bool
    temporarily_offline: bool
    offline_reason: str
    executors: int
    idle: bool
    labels: tuple[str, ...]
    description: str = ""

    @property
    def mockyard(self) -> bool:
        return self.description.startswith(MARK)

    @classmethod
    def from_api(cls, raw: Mapping[str, Any]) -> NodeState:
        name = str(raw.get("displayName") or "")
        return cls(
            name="built-in" if name == "Built-In Node" else name,
            online=not raw.get("offline"),
            temporarily_offline=bool(raw.get("temporarilyOffline")),
            offline_reason=str(raw.get("offlineCauseReason") or ""),
            executors=int(raw.get("numExecutors") or 0),
            idle=bool(raw.get("idle")),
            labels=tuple(sorted(str(x.get("name")) for x in raw.get("assignedLabels") or []
                                if x.get("name") != name)),
            description=str(raw.get("description") or ""),
        )


def node_states(computers: Mapping[str, Any] | None) -> dict[str, NodeState]:
    out = {}
    for raw in (computers or {}).get("computer") or []:
        s = NodeState.from_api(raw)
        out[s.name] = s
    return out


def parse_tools(text: str) -> dict[str, str]:
    """The launcher's `tools` file: java, user, found, missing."""
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip()
    return out


def specs_json(agents: Sequence[AgentPlan]) -> str:
    return json.dumps(node_specs(agents), sort_keys=True)
