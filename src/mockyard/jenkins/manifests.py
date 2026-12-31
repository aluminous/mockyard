"""Kubernetes objects for the real Jenkins in the hub (the `jenkins` component).

One Deployment `mockyard-jenkins/jenkins` (Recreate, one replica) from the image the fetch recipe
builds (stock `jenkins/jenkins` LTS plus one layer of pinned plugins), with:

* no setup wizard, no update-center or tool-metadata downloads, CSRF protection on (the client
  handles crumbs); unsecured unless the topology's `jenkins.security` or the project's
  Configuration as Code sets security up (docs/jenkins.md, "Security");
* pinned JVM flags (`-Xmx768m`) under a 2 GiB memory limit (1.5 GiB was OOM-killed);
* an emptyDir `JENKINS_HOME`: every pod start is a clean Jenkins, configured from code;
* the project's Jenkins folder (`casc/`, `jobs/`, `secrets/`, synced into the environment's
  share folder) at `/mockyard/jenkins`: `CASC_JENKINS_CONFIG` points at `casc/`, `SECRETS` at
  `secrets/` (each file is a `${NAME}` for Configuration as Code);
* an `init.groovy.d` script (ConfigMap) that runs on every Jenkins start after Configuration
  as Code, and again after every reset: Mockyard's settings (executors, mode, labels, quiet
  period, root URL), security and Mockyard's own admin user, then the Job DSL seeds
  `jobs/*.groovy`; it records what it did in `$JENKINS_HOME/mockyard-status.json`;
* a Secret with Mockyard's admin API token and the configured users (`/run/mockyard`);
* an init container that waits until every hostname Jenkins needs (GHES, project mocks)
  resolves, because the JVM caches failed lookups (the main container also disables the
  negative cache);
* the environment CA (docs/tls.md), when there is one: ConfigMap `mockyard-ca` mounted, the CA
  variables of curl, git, Python and Node, and an init container that writes the JVM's trust
  store (the JDK's `cacerts` plus the CA);
* readiness on `/whoAmI/api/json` (503 while Jenkins is starting; readable when secured);
* Service `jenkins` (port 80 and 8080) and CoreDNS aliases (`jenkins` plus configured names).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL
from mockyard.jenkins.agents import (
    CA_CONFIGMAP,
    CA_DIR,
    NODES_GROOVY,
    AgentPlan,
    import_ca,
    node_specs,
)

NAMESPACE = "mockyard-jenkins"
"""Not `jenkins`: a namespace of that name makes the bare name `jenkins` unresolvable in other
namespaces (the search expansion `jenkins.svc.cluster.local` answers NODATA for a namespace)."""
DEPLOYMENT = "jenkins"
SERVICE = "jenkins"
PORT = 8080
HOME = "/var/jenkins_home"
LABELS = {MANAGED_BY_LABEL: MANAGED_BY, "app.kubernetes.io/name": "jenkins"}
INIT_CONFIGMAP = "jenkins-init"
AUTH_SECRET = "jenkins-mockyard"
READINESS_PATH = "/whoAmI/api/json"
CONFIG_MOUNT = "/mockyard/jenkins"
"""The project's Jenkins folder inside the pod (`casc/`, `jobs/`, `secrets/`)."""
CONFIG_HOST_PATH = "/mockyard/share/jenkins"
AUTH_MOUNT = "/run/mockyard"
STATUS_FILE = f"{HOME}/mockyard-status.json"
INIT_FILE = f"{HOME}/init.groovy.d/mockyard.groovy"
ADMIN_USER = "mockyard"
TRUST_MOUNT = "/mockyard/trust"
CA_ENV = {
    **dict.fromkeys(("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO"),
                    f"{CA_DIR}/ca-bundle.pem"),
    "NODE_EXTRA_CA_CERTS": f"{CA_DIR}/ca.pem"}
"""How curl, git, Python and Node in the Jenkins container trust the environment CA."""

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
    """The effective plugin closure the image carries (for health checks)."""
    added: tuple[str, ...] = ()
    """The project's own plugin additions (for status)."""
    labels: tuple[str, ...] = ()
    """Labels of the built-in node (`node('jenkins-slave')` then runs there)."""
    config: bool = False
    """The project has a Jenkins folder (mounted at CONFIG_MOUNT)."""
    casc: bool = False
    """It has `casc/` (Configuration as Code at start, `CASC_JENKINS_CONFIG`)."""
    seeds: tuple[str, ...] = ()
    """Its `jobs/*.groovy` Job DSL seeds."""
    plugin_hints: tuple[str, ...] = ()
    """Keys its files use whose plugin is not in the set (shown next to a CasC or seed error)."""
    secrets: bool = False
    env: tuple[tuple[str, str], ...] = ()
    """Extra container environment (MOCKYARD_* values, the topology's `jenkins.env`)."""
    admin_token: str = ""
    """API token of Mockyard's own admin user `mockyard` (used once security is on)."""
    security: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    """Topology `jenkins.security` with every user's password and token, or None."""
    ca: str = ""
    """The environment CA's fingerprint: Jenkins and its agents trust it ("": no CA)."""
    ca_configmap: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    """ConfigMap `mockyard-ca` for the namespace, applied with it: `wire` publishes it only
    after Jenkins is ready."""
    agents: tuple[AgentPlan, ...] = ()
    """`jenkins.agents`: permanent inbound nodes, each a pod (mockyard.jenkins.agents)."""

    @property
    def url(self) -> str:
        """Jenkins's root URL as configured (the production-like name if there is one)."""
        host = next((h for h in self.hostnames if "." in h), self.hostnames[0])
        return f"http://{host}/"

    @property
    def java_opts(self) -> str:
        trust = [f"-Djavax.net.ssl.trustStore={TRUST_MOUNT}/cacerts",
                 "-Djavax.net.ssl.trustStorePassword=changeit"] if self.ca else []
        return " ".join([*JVM_FLAGS, *trust, "-Xms256m", f"-Xmx{self.heap}"])

    @property
    def auth_json(self) -> str:
        return json.dumps({"admin": {"name": ADMIN_USER, "token": self.admin_token,
                                     "password": self.admin_token},
                           "security": self.security}, sort_keys=True)


def _groovy(value: Any) -> str:
    """A Groovy literal for a JSON-able value (via JsonSlurper: no interpolation)."""
    import base64

    enc = base64.b64encode(json.dumps(value).encode()).decode("ascii")
    return (f"new groovy.json.JsonSlurper().parseText(new String("
            f"java.util.Base64.decoder.decode('{enc}'), 'UTF-8'))")


def init_script(plan: JenkinsPlan) -> str:
    """Mockyard's settings script: init.groovy.d (every start, after Configuration as Code)
    and re-run after each reset. Mockyard owns the keys it sets (they win over CasC)."""
    settings = {"executors": int(plan.executors), "labels": list(plan.labels), "url": plan.url,
                "configDir": CONFIG_MOUNT, "statusFile": STATUS_FILE, "casc": plan.casc,
                "auth": f"{AUTH_MOUNT}/mockyard.json", "agents": node_specs(plan.agents)}
    agents_groovy = NODES_GROOVY
    return f"""\
// Written by Mockyard (jenkins component, docs/jenkins.md). Runs on every Jenkins start after
// Configuration as Code, and again after every reset. Mockyard's keys win over CasC.
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import hudson.security.AuthorizationStrategy
import hudson.security.FullControlOnceLoggedInAuthorizationStrategy
import hudson.security.HudsonPrivateSecurityRealm
import hudson.security.Permission
import hudson.security.SecurityRealm
import jenkins.model.Jenkins
import jenkins.model.JenkinsLocationConfiguration

def S = {_groovy(settings)}
def j = Jenkins.get()
def uber = j.pluginManager.uberClassLoader
def status = [settings: 'ok', seeds: [:], warnings: [], security: 'unsecured',
              casc: System.getenv('CASC_JENKINS_CONFIG') ?: null]

// 1. The built-in node and the root URL (topology jenkins.executors, jenkins.labels).
j.setNumExecutors(S.executors as int)
j.setMode(hudson.model.Node.Mode.NORMAL)
def labels = new LinkedHashSet((j.labelString ?: '').split(/\\s+/).findAll {{ it }})
labels.addAll(S.labels)
j.setLabelString(labels.join(' '))
j.setQuietPeriod(0)
def loc = JenkinsLocationConfiguration.get()
loc.setUrl(S.url as String)
loc.save()

// 1b. Mockyard's agents (topology jenkins.agents), after CasC: re-created if CasC's `nodes:`
// replaced the node list; nodes CasC declares stay as declared (offline: no pod behind them).
{agents_groovy}status.agents = mockyardAgents(S.agents, true)

// 2. Security: the topology's (jenkins.security) wins; else whatever CasC set, with
// Mockyard's own admin user added so the facade and the health checks can log in.
def authFile = new File(S.auth as String)
def auth = authFile.exists() ? new JsonSlurper().parse(authFile) : [:]
def ensureUser = {{ realm, String name, String password, String token ->
    def user = realm.getUser(name)
    if (user == null) {{
        user = realm.createAccount(name, password)
    }} else {{
        user.addProperty(HudsonPrivateSecurityRealm.Details.fromPlainPassword(password))
    }}
    if (token) {{
        def p = user.getProperty(jenkins.security.ApiTokenProperty)
        if (p == null) {{ p = new jenkins.security.ApiTokenProperty(); user.addProperty(p) }}
        if (!p.tokenStore.tokenListSortedByName.any {{ it.name == 'mockyard' }}) {{
            p.tokenStore.addFixedNewToken('mockyard', token)
        }}
    }}
    user.save()
}}
def matrixClass = {{ name -> try {{ uber.loadClass(name) }} catch (Throwable e) {{ null }} }}
def grant = {{ strategy, Permission perm, String sid ->
    def pe = matrixClass('org.jenkinsci.plugins.matrixauth.PermissionEntry')
    def at = matrixClass('org.jenkinsci.plugins.matrixauth.AuthorizationType')
    if (pe != null && at != null) {{
        strategy.add(perm, pe.newInstance(Enum.valueOf(at, 'USER'), sid))
    }} else {{
        strategy.add(perm, sid)
    }}
}}
def findPermission = {{ String id ->
    def p = Permission.all.find {{ "${{it.group.title}}/${{it.name}}" == id }}
    if (p == null) {{ throw new IllegalArgumentException("unknown permission ${{id}}") }}
    p
}}
def sec = auth.security
if (sec == null && !S.casc) {{
    // Neither the topology nor CasC configures security: an unsecured test Jenkins.
    j.setSecurityRealm(SecurityRealm.NO_AUTHENTICATION)
    j.setAuthorizationStrategy(AuthorizationStrategy.UNSECURED)
}}
if (sec != null) {{
    def realm = j.securityRealm instanceof HudsonPrivateSecurityRealm ? j.securityRealm :
        new HudsonPrivateSecurityRealm(false, false, null)
    j.setSecurityRealm(realm)
    sec.users.each {{ u ->
        ensureUser(realm, u.name as String, u.password as String, u.token as String)
    }}
    def matrix = matrixClass('hudson.security.ProjectMatrixAuthorizationStrategy')
    if (matrix != null) {{
        def s = matrix.newInstance()
        grant(s, Jenkins.ADMINISTER, auth.admin.name as String)
        sec.users.each {{ u ->
            if (u.admin) {{ grant(s, Jenkins.ADMINISTER, u.name as String) }}
            u.permissions.each {{ id -> grant(s, findPermission(id as String), u.name as String) }}
        }}
        if (sec.anonymous_read) {{ grant(s, Jenkins.READ, 'anonymous') }}
        j.setAuthorizationStrategy(s)
        status.security = 'matrix'
    }} else {{
        def s = new FullControlOnceLoggedInAuthorizationStrategy()
        s.setAllowAnonymousRead(sec.anonymous_read as boolean)
        j.setAuthorizationStrategy(s)
        status.security = 'logged-in users can do anything'
    }}
}} else if (!(j.authorizationStrategy instanceof AuthorizationStrategy.Unsecured)) {{
    if (j.securityRealm == SecurityRealm.NO_AUTHENTICATION) {{
        j.setSecurityRealm(new HudsonPrivateSecurityRealm(false, false, null))
        status.warnings << ('Configuration as Code sets an authorization strategy but no ' +
                            'security realm: Mockyard enabled Jenkins\\'s own user database')
    }}
    status.security = 'from Configuration as Code: ' + j.authorizationStrategy.class.simpleName
}}
if (j.securityRealm instanceof HudsonPrivateSecurityRealm && auth.admin) {{
    ensureUser(j.securityRealm, auth.admin.name as String, auth.admin.password as String,
               auth.admin.token as String)
    def strategy = j.authorizationStrategy
    def matrices = ['hudson.security.GlobalMatrixAuthorizationStrategy',
                    'hudson.security.ProjectMatrixAuthorizationStrategy']
    if (sec == null && strategy.class.name in matrices) {{
        grant(strategy, Jenkins.ADMINISTER, auth.admin.name as String)
    }} else if (sec == null && !(strategy instanceof FullControlOnceLoggedInAuthorizationStrategy)
               && !(strategy instanceof AuthorizationStrategy.Unsecured)) {{
        status.warnings << ("authorization strategy ${{strategy.class.name}}: Mockyard cannot " +
                            "grant its own user `mockyard` admin rights; give them in CasC")
    }}
}} else if (!(j.securityRealm == SecurityRealm.NO_AUTHENTICATION)) {{
    status.warnings << ("security realm ${{j.securityRealm.class.name}}: Mockyard's user " +
                        "`mockyard` exists only in Jenkins's own user database")
}}
j.save()

// 3. Job DSL seeds (jobs/*.groovy), trusted: they are the project's own files, like
// Configuration as Code itself (no script approval, no sandbox), run as the system: the
// caller (a reset through the script console) may have lost its rights to the security
// CasC or step 2 just set up.
def seeds = new File(S.configDir as String, 'jobs')
def asSystem = hudson.security.ACL.as2(hudson.security.ACL.SYSTEM2)
try {{ if (seeds.isDirectory()) {{
    def jm = uber.loadClass('javaposse.jobdsl.plugin.JenkinsJobManagement')
        .newInstance(System.out, System.getenv(), new File(S.configDir as String))
    seeds.listFiles().findAll {{ it.name.endsWith('.groovy') }}.sort {{ it.name }}.each {{ f ->
        try {{
            def loader = uber.loadClass('javaposse.jobdsl.dsl.DslScriptLoader').newInstance(jm)
            def items = loader.runScript(f.text)
            status.seeds[f.name] = [ok: true, jobs: items.jobs.collect {{ it.jobName }}]
        }} catch (Throwable e) {{
            status.seeds[f.name] = [ok: false, error: e.toString()]
            println("mockyard: Job DSL seed ${{f.name}} failed: ${{e}}")
        }}
    }}
}} }} finally {{ asSystem.close() }}
new File(S.statusFile as String).text = JsonOutput.toJson(status)
println('mockyard: Jenkins configured ' + JsonOutput.toJson(status))
"""


AGENTS_CASC = "mockyard-agents.yaml"


def agents_casc(plan: JenkinsPlan) -> str:
    """Mockyard's agent nodes as Configuration as Code, loaded after the project's own CasC
    files: JCasC's `jenkins.nodes` replaces the whole node list and concatenates the lists of
    several files, so with a project that declares `nodes:` Mockyard's nodes stay in that
    list instead of being deleted (and their agents disconnected) at every reset. The settings
    script re-asserts them afterwards either way."""
    import yaml

    from mockyard.jenkins.agents import MARK, REMOTE_FS, deployment_name

    nodes = [{"permanent": {
        "name": s["node"], "nodeDescription": f"{MARK}: {s['agent']} (pod "
        f"{deployment_name(s['node'])})", "labelString": s["labels"],
        "numExecutors": s["executors"], "mode": s["mode"].upper(), "remoteFS": REMOTE_FS,
        "launcher": {"inbound": {"webSocket": True}}, "retentionStrategy": "always"}}
        for s in node_specs(plan.agents)]
    return "# Written by Mockyard (docs/jenkins.md, Agents)\n" + yaml.safe_dump(
        {"jenkins": {"nodes": nodes}}, sort_keys=False)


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


def container_env(plan: JenkinsPlan) -> list[dict[str, str]]:
    env = [{"name": "JAVA_OPTS", "value": plan.java_opts},
           {"name": "JENKINS_HOME", "value": HOME},
           {"name": "MOCKYARD_JENKINS_CONFIG", "value": CONFIG_MOUNT}]
    if plan.casc:
        casc = f"{CONFIG_MOUNT}/casc"
        if plan.agents:  # Mockyard's nodes in the node list CasC sets (see agents_casc)
            casc += f",{HOME}/init.groovy.d/{AGENTS_CASC}"
        env.append({"name": "CASC_JENKINS_CONFIG", "value": casc})
    if plan.secrets:
        env.append({"name": "SECRETS", "value": f"{CONFIG_MOUNT}/secrets"})
    own = dict(plan.env)  # the topology's jenkins.env wins over the CA variables
    env += [{"name": k, "value": v} for k, v in
            ({**CA_ENV, **own} if plan.ca else own).items()]
    return env


def manifests(plan: JenkinsPlan) -> list[dict[str, Any]]:
    ns = plan.namespace
    meta = {"namespace": ns, "labels": dict(LABELS)}
    probe = {"httpGet": {"path": READINESS_PATH, "port": PORT}}
    mounts = [
        {"name": "home", "mountPath": HOME},
        {"name": "init", "mountPath": f"{HOME}/init.groovy.d", "readOnly": True},
        {"name": "auth", "mountPath": AUTH_MOUNT, "readOnly": True},
    ]
    volumes: list[dict[str, Any]] = [
        {"name": "home", "emptyDir": {}},
        {"name": "init", "configMap": {"name": INIT_CONFIGMAP}},
        {"name": "auth", "secret": {"secretName": AUTH_SECRET, "defaultMode": 0o440}},
    ]
    if plan.config:
        mounts.append({"name": "config", "mountPath": CONFIG_MOUNT, "readOnly": True})
        volumes.append({"name": "config", "hostPath": {"path": CONFIG_HOST_PATH,
                                                         "type": "DirectoryOrCreate"}})
    if plan.ca:
        mounts += [{"name": "ca", "mountPath": CA_DIR, "readOnly": True},
                   {"name": "trust", "mountPath": TRUST_MOUNT, "readOnly": True}]
        volumes += [{"name": "ca", "configMap": {"name": CA_CONFIGMAP}},
                    {"name": "trust", "emptyDir": {}}]
    container: dict[str, Any] = {
        "name": "jenkins",
        "image": plan.image,
        "imagePullPolicy": "IfNotPresent",
        "env": container_env(plan),
        "ports": [{"name": "http", "containerPort": PORT}],
        "startupProbe": {**probe, "periodSeconds": 2, "failureThreshold": 300},
        "readinessProbe": {**probe, "periodSeconds": 3, "failureThreshold": 3},
        "resources": {
            "requests": {"cpu": "100m", "memory": plan.memory_request},
            "limits": {"memory": plan.memory_limit},
        },
        "volumeMounts": mounts,
    }
    pod: dict[str, Any] = {
        "terminationGracePeriodSeconds": 10,
        "securityContext": {"fsGroup": 1000, "runAsUser": 1000},
        "containers": [container],
        "volumes": volumes,
    }
    if plan.wait_for:
        pod["initContainers"] = [{
            "name": "wait-for-names",
            "image": plan.image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["sh", "-c", wait_script(plan.wait_for)],
            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}},
        }]
    if plan.ca:
        store = f"{TRUST_MOUNT}/cacerts"
        pod.setdefault("initContainers", []).append({
            "name": "trust-store",
            "image": plan.image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["sh", "-c", "set -eu; cp /opt/java/openjdk/lib/security/cacerts "
                        f"{store}; {import_ca(store)}"],
            "volumeMounts": [{"name": "ca", "mountPath": CA_DIR, "readOnly": True},
                             {"name": "trust", "mountPath": TRUST_MOUNT}],
            "resources": {"requests": {"cpu": "10m", "memory": "64Mi"}},
        })
    # A changed init script (executors, labels, URL) or users roll the pod; so does CasC or
    # secrets on/off (env). Edited CasC, seed and secret files do not: `wire`, `config push`
    # and every reset re-apply them in place.
    data = {"mockyard.groovy": init_script(plan)}
    if plan.casc and plan.agents:
        data[AGENTS_CASC] = agents_casc(plan)
    rolls = _hash(json.dumps(data, sort_keys=True) + plan.auth_json + plan.ca)
    return [
        {"apiVersion": "v1", "kind": "Namespace",
         "metadata": {"name": ns, "labels": {MANAGED_BY_LABEL: MANAGED_BY}}},
        *([plan.ca_configmap] if plan.ca_configmap else []),
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": INIT_CONFIGMAP, **meta},
         "data": data},
        {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
         "metadata": {"name": AUTH_SECRET, **meta},
         "stringData": {"mockyard.json": plan.auth_json, "admin-token": plan.admin_token}},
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
                        "annotations": {"mockyard.io/init-hash": rolls},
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
