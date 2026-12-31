"""The `jenkins` hub component: the real Jenkins (docs/jenkins.md).

Opt in with a top-level `jenkins:` section in the topology (or `components: [jenkins]` on the
hub). The image is built by the fetch recipe `jenkins` for the node platform into the fetch
cache, and the hub's node pulls it through the registry proxy. Jenkins is installed after the
emulators, and its
pod's init container waits until every emulator hostname resolves, so the JVM never caches a
failed lookup of the GHES or a mock hostname. The manifests are in `mockyard.jenkins.manifests`.

Health (`wait_ready`, `status`) goes through the API server's Service proxy, no port-forward:
`/api/json` answers, and every plugin of the effective set is installed and active. When
security is on (anonymous gets 403), the same requests run inside the pod as Mockyard's own
admin user (`exec_jenkins`). The project's plugin additions, Jenkins folder (Configuration as
Code, Job DSL seeds, secrets) and users are planned here too (`effective_lock`,
`complete_plan`, `sync_project_config`, `auth`).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import yaml

from mockyard.cluster import disk, dns, env_ca
from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.profiles import Profile
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.jenkins import agents as agent_pods
from mockyard.jenkins.agents import AgentPlan
from mockyard.jenkins.manifests import (
    CONFIG_MOUNT,
    DEPLOYMENT,
    NAMESPACE,
    PORT,
    SERVICE,
    STATUS_FILE,
    JenkinsPlan,
    manifests,
    service_fqdn,
)

if TYPE_CHECKING:
    from mockyard.cluster.handle import ClusterHandle
    from mockyard.cluster.kubectl import Kubectl
    from mockyard.cluster.status import Check
    from mockyard.fetch.lock import Lock

log = logging.getLogger("mockyard.cluster")
NAME = "jenkins"


def recipe_version() -> str:
    """The Jenkins version the fetch recipe builds (`2.479.1`): the declared `core`, which
    must also be the base image's tag."""
    from mockyard.fetch.jenkins_plugins import load_declared
    from mockyard.fetch.oci import parse_reference

    declared = load_declared()
    tag = (parse_reference(declared.image).tag or "").split("-", 1)[0]
    if tag != declared.core:
        raise MockyardError(f"data/jenkins-plugins.yaml: core {declared.core} but image tag "
                            f"{tag}; they must name the same Jenkins")
    return declared.core


def pinned_plugins() -> tuple[str, ...]:
    """The packaged default closure (a project's effective set: `effective_lock`)."""
    from mockyard.fetch.lock import packaged_lock

    return tuple(sorted(f.name for f in packaged_lock().files_for("jenkins-plugin")))


# -- the project's plugins, config, secrets, users ---------------------------------------------
def additions(env: Any) -> dict[str, str | None]:
    spec = env.topology.jenkins
    if spec is None:
        return {}
    try:
        return spec.additions()
    except ValueError as e:
        raise MockyardError(f"jenkins: {e}") from None


def effective_lock(env: Any, lock: Lock | None = None, *, strict: bool = True) -> Lock:
    """The plugin closure this topology runs, as a Lock (files + `jenkins:` section): the
    packaged default without additions; with them, the project's lock, which must have been
    resolved for exactly this request (else `mockyard lock update -f` is needed: `strict`
    raises, otherwise the default set is returned with a warning, for status and names)."""
    from mockyard.fetch import jenkins_plugins as jp
    from mockyard.fetch.lock import Lock, packaged_lock

    packaged = packaged_lock()
    add = additions(env)
    if not add:
        return Lock(files=packaged.files_for(jp.PURPOSE), jenkins=packaged.jenkins)
    lock = lock if lock is not None else env.lock
    why = jp.lock_current(lock, jp.load_declared(), add, packaged)
    if why is None:
        assert lock is not None
        return Lock(files=lock.files_for(jp.PURPOSE), jenkins=lock.jenkins)
    src = env.topology.source
    message = (f"the lock {env.lock_path or ''} does not hold this topology's Jenkins plugins "
               f"(jenkins.plugins: {', '.join(add)}): {why}")
    hint = (f"run `mockyard lock update{f' -f {src}' if src else ''}`: it resolves the "
            "additions with their dependencies and pins them in the project's lock")
    if strict:
        raise MockyardError(message, hint=hint)
    log.warning("%s (%s)", message, hint)
    return Lock(files=packaged.files_for(jp.PURPOSE), jenkins=packaged.jenkins)


def _token() -> str:
    """An API token in Jenkins's fixed-token format: `11` and 32 hex characters."""
    import secrets

    return "11" + secrets.token_hex(16)


def auth(env: Any) -> dict[str, Any]:
    """Mockyard's admin token and every `jenkins.security` user's password and token,
    generated once per environment (`.mockyard/<env>/jenkins-auth.json`, mode 0600); a
    password given in the topology wins."""
    import secrets

    path = env.layout.root / "jenkins-auth.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    changed = not data
    data.setdefault("admin_token", _token())
    users = data.setdefault("users", {})
    spec = env.topology.jenkins
    for u in (spec.security.users if spec is not None and spec.security else []):
        cur = users.setdefault(u.name, {})
        want = u.password or cur.get("password") or secrets.token_urlsafe(12)
        if cur.get("password") != want or "token" not in cur:
            cur.update(password=want, token=cur.get("token") or _token())
            changed = True
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.chmod(0o600)
        tmp.replace(path)
    return data


def root_url(env: Any) -> str:
    spec = env.topology.jenkins
    hosts = list(spec.hostnames) if spec is not None else []
    return f"http://{next((h for h in hosts if '.' in h), 'jenkins')}/"


def variables(env: Any) -> dict[str, str]:
    a = auth(env)
    v = {"jenkins.url": root_url(env), "jenkins.namespace": NAMESPACE,
         "jenkins.config": CONFIG_MOUNT}
    for name, u in sorted(a["users"].items()):
        v[f"jenkins.users.{name}.password"] = u["password"]
        v[f"jenkins.users.{name}.token"] = u["token"]
    return v


def _env_name(variable: str) -> str:
    return "MOCKYARD_" + re.sub(r"[^A-Z0-9]+", "_", variable.upper()).strip("_")


def container_variables(env: Any) -> dict[str, str]:
    """MOCKYARD_* values for the Jenkins container (and so `${MOCKYARD_...}` in CasC): every
    emulator and mock URL and host, the Jenkins root URL. No tokens."""
    out = {"MOCKYARD_JENKINS_URL": root_url(env)}
    if env.emulators_enabled:
        from mockyard.cluster.emulators import emulator_variables, mock_hostnames

        raw = emulator_variables(env.emulator_plan(), mock_hostnames(env.topology.mounts.mocks))
        out.update({_env_name(k): v for k, v in raw.items() if k != "emulators.image"})
    return out


def complete_plan(env: Any, base: JenkinsPlan, spec: Any) -> JenkinsPlan:
    """The plan with the project's Jenkins folder, environment, admin token and users."""
    from dataclasses import replace

    from mockyard.cluster.setup import render

    config, secrets_dir = spec.config, spec.secrets
    casc = config is not None and any((config / "casc").glob("**/*.y*ml"))
    seeds = tuple(sorted(p.name for p in (config / "jobs").glob("*.groovy"))) if config else ()
    a = auth(env)
    security = None
    if spec.security is not None:
        users = [{"name": u.name, "password": a["users"][u.name]["password"],
                  "token": a["users"][u.name]["token"], "admin": u.admin,
                  "permissions": list(u.permissions)} for u in spec.security.users]
        if any(u["permissions"] for u in users) and "matrix-auth" not in base.plugins:
            raise MockyardError(
                "jenkins.security: users with `permissions` need the matrix-auth plugin",
                hint="add `matrix-auth` to jenkins.plugins (then `mockyard lock update -f`), "
                "or give the users `admin: true` (logged-in users can do anything)")
        security = {"users": users, "anonymous_read": spec.security.anonymous_read}
    values = container_variables(env)
    variables_: dict[str, str] | None = None
    if spec.env or any(a.env for a in spec.agents):
        variables_ = env.setup_variables(env.hub)
    if spec.env:
        assert variables_ is not None
        values.update({k: render(v, variables_, f"jenkins.env.{k}")
                       for k, v in spec.env.items()})
    agents = tuple(AgentPlan(
        name=ag.name, image=ag.image, nodes=tuple(ag.node_names()), labels=tuple(ag.labels),
        executors=ag.executors, mode=ag.mode, replicas=ag.replicas,
        env=tuple(sorted({**container_variables(env), **{
            k: render(v, variables_ or {}, f"jenkins.agents.{ag.name}.env.{k}")
            for k, v in ag.env.items()}}.items())),
        resources={k: dict(v) for k, v in ag.resources.items()}) for ag in spec.agents)
    # Read-only callers (no image: status, URLs) never create the CA.
    ca = env.emulator_ca(create=bool(base.image)) if env.emulators_enabled else None
    ca_configmap = env_ca.configmaps(ca, [base.namespace], env.workspace)[0] if ca else None
    return replace(base, ca=ca.fingerprint if ca else "", ca_configmap=ca_configmap,
                   config=config is not None or secrets_dir is not None, casc=casc,
                   seeds=seeds, secrets=secrets_dir is not None,
                   env=tuple(sorted(values.items())), admin_token=a["admin_token"],
                   security=security, agents=agents, plugin_hints=tuple(
                       missing_plugin_hints(config, [*base.plugins, *additions(env)])))


def _secret_files(spec: Any) -> dict[str, str | Path]:
    if spec.secrets is None or (spec.config is not None and
                                spec.secrets == spec.config / "secrets"):
        return {}
    return {f"secrets/{p.name}": p for p in sorted(spec.secrets.iterdir())
            if p.is_file() and not p.name.startswith(".")}


def unpushed_config(env: Any) -> list[str]:
    """What `sync_project_config` would change (`Environment.unpushed_config`)."""
    from mockyard.cluster.emulators import unsynced

    spec = env.topology.jenkins
    if spec.config is None and spec.secrets is None:
        return []
    return unsynced(spec.config, env.layout.share / "jenkins", _secret_files(spec))


def sync_project_config(env: Any) -> bool:
    """Mirror `jenkins.config` into `share/jenkins` (the pod's CONFIG_MOUNT), plus the files
    of a separate `jenkins.secrets` folder as `secrets/<name>`. True if anything changed."""
    from mockyard.cluster.emulators import sync_config

    spec = env.topology.jenkins
    dest = env.layout.share / "jenkins"
    if spec is None or (spec.config is None and spec.secrets is None):
        if not dest.exists():
            return False
        return sync_config(None, dest, {})
    generated = _secret_files(spec)
    for f in (spec.config / "casc").glob("**/*.y*ml") if spec.config else ():
        try:
            yaml.safe_load(f.read_text())
        except yaml.YAMLError as e:
            raise MockyardError(f"jenkins.config: {f} is not valid YAML: {e}") from None
    with timing.span("sync jenkins config") as s:
        changed = sync_config(spec.config, dest, generated)
        s.detail["changed"] = changed
    if changed:
        log.info("jenkins config synced from %s", spec.config or spec.secrets)
    return changed


# Keys in CasC or Job DSL files and the plugin that provides them (a hint next to the JCasC
# or Job DSL error, never a check of its own).
KEY_PLUGINS = {
    "gitHubApp": "github-branch-source", "organizationFolder": "branch-api",
    "gitHubBranchDiscovery": "github-branch-source", "gitHubConfiguration": "github",
    "githubPluginConfig": "github", "projectMatrix": "matrix-auth",
    "globalMatrix": "matrix-auth", "authorizationMatrix": "matrix-auth",
    "genericTrigger": "generic-webhook-trigger", "sshHostKeyVerificationStrategy": "ssh-slaves",
    "kubernetes": "kubernetes", "basicSSHUserPrivateKey": "ssh-credentials",
}


def missing_plugin_hints(config: Path | None, plugins: Sequence[str]) -> list[str]:
    if config is None:
        return []
    out = []
    have = set(plugins)
    for f in sorted([*(config / "casc").glob("**/*.y*ml"), *(config / "jobs").glob("*.groovy")]):
        text = f.read_text(errors="replace")
        for key, plugin in KEY_PLUGINS.items():
            if plugin not in have and re.search(rf"\b{key}\s*[:({{]", text):
                out.append(f"{f.relative_to(config)} uses `{key}` ({plugin} is not in the "
                           "plugin set: add it to jenkins.plugins)")
    return out


# -- talking to the running Jenkins without a port-forward -------------------------------------
_CURL = """\
set -e
a="mockyard:$(cat /run/mockyard/admin-token)"
j=$(mktemp)
trap 'rm -f "$j"' EXIT
c=$(curl -s -g -u "$a" -c "$j" -b "$j" http://127.0.0.1:8080/crumbIssuer/api/json \\
    | sed -n 's/.*"crumb":"\\([^"]*\\)".*/\\1/p')
if [ "$1" = POST ]; then
  curl -sS -g -u "$a" -c "$j" -b "$j" ${c:+-H "Jenkins-Crumb: $c"} --data-urlencode "script@-" \\
    "http://127.0.0.1:8080$2"
else
  curl -sS -g -f -u "$a" -b "$j" "http://127.0.0.1:8080$2"
fi
"""


def exec_jenkins(kubectl: Kubectl, plan: JenkinsPlan, method: str, path: str, *,
                 script: str | None = None, timeout: float = 120) -> str | None:
    """GET a path, or POST a script to `/scriptText`, inside the Jenkins pod as Mockyard's
    admin user (works whatever security is configured); None if it fails."""
    res = kubectl.run("exec", "-i", f"deployment/{DEPLOYMENT}", "-n", plan.namespace,
                      "-c", "jenkins", "--", "sh", "-c", _CURL, "sh", method, path,
                      input=script, timeout=timeout, check=False)
    return res.stdout if res.ok else None


def reapply(kubectl: Kubectl, plan: JenkinsPlan) -> dict[str, Any]:
    """Configuration as Code again, then Mockyard's settings and seeds (scripts.reapply)."""
    from mockyard.jenkins import scripts

    out = exec_jenkins(kubectl, plan, "POST", "/scriptText", script=scripts.reapply())
    if out is None:
        raise MockyardError("Jenkins: could not re-apply its configuration (the pod does not "
                            "answer)", hint=f"`mockyard kubectl hub -- -n {plan.namespace} "
                            "logs deploy/jenkins`")
    try:
        return dict(scripts.parse_result(out, "reapply"))
    except scripts.ScriptError as e:
        raise MockyardError(f"Jenkins: re-applying the configuration failed: "
                            f"{casc_error(out) or str(e)}",
                            hint="; ".join(plan.plugin_hints) or None) from None


def config_status(kubectl: Kubectl, plan: JenkinsPlan) -> dict[str, Any] | None:
    """`$JENKINS_HOME/mockyard-status.json`, written by the settings script."""
    res = kubectl.run("exec", f"deployment/{DEPLOYMENT}", "-n", plan.namespace, "-c",
                      "jenkins", "--", "cat", STATUS_FILE, timeout=30, check=False)
    if not res.ok:
        return None
    try:
        return dict(json.loads(res.stdout))
    except ValueError:
        return None


_CASC_ERROR = re.compile(
    r"(io\.jenkins\.plugins\.casc\.[A-Za-z.]*Exception|ConfiguratorException"
    r"|UnknownAttributesException|UnknownConfiguratorException)[^\n]*")


def casc_error(text: str) -> str | None:
    """The first Configuration as Code error in a log or script output."""
    m = _CASC_ERROR.search(text)
    return m.group(0).strip() if m else None


def startup_error(kubectl: Kubectl, plan: JenkinsPlan) -> str | None:
    """A Configuration as Code error that stopped Jenkins from starting (from its log)."""
    res = kubectl.run("logs", f"deployment/{DEPLOYMENT}", "-n", plan.namespace, "-c", "jenkins",
                      "--tail=400", timeout=30, check=False)
    return casc_error(res.stdout) if res.ok else None


def aliases(plan: JenkinsPlan) -> list[dns.AliasRule]:
    """CoreDNS aliases in the hub: every Jenkins hostname -> its Service."""
    target = service_fqdn(plan.namespace)
    return [dns.AliasRule(h, target) for h in plan.hostnames]


# -- health through the API server proxy -------------------------------------------------------
def proxy_get(kubectl: Kubectl, path: str, params: dict[str, Any] | None = None, *,
              namespace: str = NAMESPACE, timeout: float = 20,
              plan: JenkinsPlan | None = None) -> dict[str, Any] | None:
    """GET a Jenkins JSON endpoint through the Service proxy; None if it does not answer.
    With `plan`, a refused request (security on) is repeated inside the pod as Mockyard's
    admin user."""
    query = f"?{urlencode(params)}" if params else ""
    res = kubectl.run(
        "get", "--raw",
        f"/api/v1/namespaces/{namespace}/services/{SERVICE}:http/proxy{path}{query}",
        timeout=timeout, check=False,
    )
    text = res.stdout if res.ok else None
    if text is None and plan is not None and ("403" in res.stderr or "401" in res.stderr
                                              or "Forbidden" in res.stderr):
        text = exec_jenkins(kubectl, plan, "GET", f"{path}{query}", timeout=timeout)
    if text is None:
        return None
    try:
        return dict(json.loads(text))
    except ValueError:
        return None


@dataclass(frozen=True)
class JenkinsHealth:
    up: bool
    executors: int = 0
    active: tuple[str, ...] = ()
    inactive: tuple[str, ...] = ()
    """Installed but not active (failed to load, or disabled)."""
    missing: tuple[str, ...] = ()
    """Pinned but not installed at all."""
    extra: tuple[str, ...] = ()
    """Active plugins Jenkins added itself (detached from core), not in the pin list."""
    unmet: tuple[str, ...] = ()
    """`plugin needs dependency` for required dependencies that are not installed and active."""
    labels: tuple[str, ...] = ()
    """Labels the built-in node carries (its own `built-in` included)."""
    missing_labels: tuple[str, ...] = ()
    """Configured labels (topology jenkins.labels) the built-in node does not have."""

    @property
    def failed(self) -> tuple[str, ...]:
        return (*self.inactive, *self.missing, *self.unmet)

    @property
    def ok(self) -> bool:
        return self.up and not self.failed


def health(kubectl: Kubectl, plan: JenkinsPlan) -> JenkinsHealth:
    def get(path: str, params: dict[str, Any]) -> dict[str, Any] | None:
        return proxy_get(kubectl, path, params, namespace=plan.namespace, plan=plan)

    info = get("/api/json", {"tree": "mode,numExecutors"})
    if info is None:
        return JenkinsHealth(up=False)
    raw = get("/pluginManager/api/json",
              {"depth": 1,
               "tree": "plugins[shortName,active,enabled,dependencies[shortName,optional]]"}) or {}
    plugins = {str(p.get("shortName")): bool(p.get("active")) for p in raw.get("plugins") or []}
    unmet = sorted(
        f"{p.get('shortName')} needs {d.get('shortName')}"
        for p in raw.get("plugins") or []
        for d in p.get("dependencies") or []
        if not d.get("optional") and not plugins.get(str(d.get("shortName")))
    )
    pinned = set(plan.plugins)
    node = get("/computer/(built-in)/api/json", {"tree": "assignedLabels[name]"}) or {}
    labels = tuple(sorted(str(x.get("name")) for x in node.get("assignedLabels") or []))
    return JenkinsHealth(
        up=True,
        executors=int(info.get("numExecutors") or 0),
        active=tuple(sorted(n for n, a in plugins.items() if a)),
        inactive=tuple(sorted(n for n, a in plugins.items() if not a and n in pinned)),
        missing=tuple(sorted(pinned - set(plugins))),
        extra=tuple(sorted(n for n, a in plugins.items() if a and n not in pinned)),
        unmet=tuple(unmet),
        labels=labels,
        missing_labels=tuple(sorted(set(plan.labels) - set(labels))),
    )


def config_problems(status: dict[str, Any] | None) -> list[str]:
    """Failed Job DSL seeds in the settings script's status."""
    seeds = (status or {}).get("seeds") or {}
    return [f"jobs/{name}: {s.get('error')}" for name, s in sorted(seeds.items())
            if not s.get("ok")]


def config_check(kubectl: Kubectl, plan: JenkinsPlan) -> Check | None:
    """What the project's Jenkins folder and security did (`jenkins config`)."""
    from mockyard.cluster.status import Check

    if not (plan.config or plan.security):
        return None
    status = config_status(kubectl, plan)
    if status is None:
        return Check("jenkins config", "fail", f"no {STATUS_FILE}: Mockyard's settings script "
                     "did not run (see the Jenkins log)")
    problems = config_problems(status)
    seeds = status.get("seeds") or {}
    jobs = sum(len(s.get("jobs") or []) for s in seeds.values())
    detail = ("Configuration as Code applied" if status.get("casc") else "no casc/") + (
        f", {len(seeds) - len(problems)}/{len(seeds)} Job DSL seed(s) ok ({jobs} job(s))"
        if seeds else "") + f", security: {status.get('security')}"
    detail += "".join(f"; warning: {w}" for w in status.get("warnings") or [])
    if problems:
        return Check("jenkins config", "fail",
                     "; ".join([detail, *problems, *plan.plugin_hints]))
    return Check("jenkins config", "ok", detail)


def checks(kubectl: Kubectl, plan: JenkinsPlan) -> list[Check]:
    from mockyard.cluster.status import Check

    h = health(kubectl, plan)
    if not h.up:
        casc = startup_error(kubectl, plan) if plan.casc else None
        if casc:
            return [Check("jenkins", "fail", "; ".join([
                f"Configuration as Code failed, Jenkins did not start: {casc}",
                *plan.plugin_hints]))]
        return [Check("jenkins", "fail", f"not answering (deployment {plan.namespace}/"
                                         f"{DEPLOYMENT}); see `kubectl -n {plan.namespace} "
                                         "logs deploy/jenkins`")]
    added = f", {len(plan.added)} added by the project: {', '.join(plan.added)}" \
        if plan.added else ""
    detail = (f"{len(h.active)} plugin(s) active, {len(h.failed)} failed"
              + (f": {', '.join(h.failed)}" if h.failed else "")
              + f" ({len(plan.plugins)} pinned{added})")
    labels = f", labels {' '.join(h.labels) or '(none)'}"
    if h.missing_labels:
        up = Check("jenkins", "fail", f"built-in node lacks label(s) {', '.join(h.missing_labels)} "
                                      f"(topology jenkins.labels){labels}")
    else:
        up = Check("jenkins", "ok", f"healthy, {h.executors} executor(s), {plan.url}{labels}")
    out = [up, Check("jenkins plugins", "ok" if not h.failed else "fail", detail),
           disk_check(kubectl, plan)]
    if (cfg := config_check(kubectl, plan)) is not None:
        out.append(cfg)
    if (ag := agents_check(kubectl, plan)) is not None:
        out.append(ag)
    return out


def low_disk_note(kubectl: Kubectl, plan: JenkinsPlan) -> str:
    """For a Jenkins that did not start: "; its disk is low: ..." when the filesystem of
    `JENKINS_HOME` has less than the warning margin free ("" otherwise, or unreadable)."""
    res = kubectl.run("exec", f"deployment/{DEPLOYMENT}", "-n", plan.namespace, "--", "df",
                      "-Pk", "/var/jenkins_home", timeout=20, check=False)
    spaces = disk.parse_df(res.stdout) if res.ok else []
    if not spaces or spaces[0].free >= disk.WARN_BELOW:
        return ""
    return (f"; its disk is low: {disk.human(spaces[0].free)} free on the node's disk "
            f"({disk.JENKINS_BREAKS}); free space, then `mockyard up` again")


def disk_check(kubectl: Kubectl, plan: JenkinsPlan) -> Check:
    """`jenkins disk`: what Jenkins' own node monitors measured, and whether it took a node
    offline for it (then builds wait in the queue and nothing else says why)."""
    from mockyard.cluster.status import Check
    from mockyard.jenkins.diagnose import node_disks

    raw = proxy_get(kubectl, "/computer/api/json", namespace=plan.namespace, plan=plan)
    if raw is None:
        return Check("jenkins disk", "warn", "cannot read Jenkins' node monitors "
                     "(/computer/api/json does not answer)")
    disks = node_disks(raw)
    off = [d for d in disks if d.offline]
    low = [d for d in disks if d.low and not d.offline]
    if off:
        return Check("jenkins disk", "fail", "offline for lack of disk space: "
                     + "; ".join(d.describe() for d in off) + "; builds for these nodes wait "
                     "in the queue. Free space on the node's disk (the `disk` check); Jenkins "
                     "measures about hourly and puts the node back online by itself")
    if low:
        return Check("jenkins disk", "warn", "low: " + "; ".join(d.describe() for d in low)
                     + ", and its builds then wait in the queue")
    read = [d for d in disks if d.free is not None]
    if not read:
        return Check("jenkins disk", "ok", "no reading yet (Jenkins measures after it starts "
                     "and then about hourly)")
    return Check("jenkins disk", "ok", "; ".join(d.describe() for d in read)
                 + "; Jenkins' own reading, refreshed about hourly")


# -- agents (mockyard.jenkins.agents) -------------------------------------------------------------
AGENT_TIMEOUT = 300.0
"""How long `up` waits for every agent to connect (the first pull of a big toolchain image)."""
_POD_FATAL = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "CrashLoopBackOff",
              "CreateContainerError", "CreateContainerConfigError", "RunContainerError")


def agent_url(plan: JenkinsPlan) -> str:
    """Where agents connect (WebSocket): the Service's HTTP port, no DNS alias needed."""
    return f"http://{service_fqdn(plan.namespace)}:{PORT}/"


def jenkins_image(kubectl: Kubectl, plan: JenkinsPlan) -> str:
    """The Jenkins image (the agents' init container): the plan's, else the running one's."""
    if plan.image:
        return plan.image
    d = kubectl.get_json("deployment", DEPLOYMENT, namespace=plan.namespace)
    return str(d["spec"]["template"]["spec"]["containers"][0]["image"])


def sync_agents(kubectl: Kubectl, plan: JenkinsPlan,
                agents: Sequence[AgentPlan] | None = None, *, restore: bool = True
                ) -> dict[str, Any]:
    """Create / re-assert the agents' Jenkins nodes, then their Secret and Deployments (one
    per node; others are deleted). `agents` overrides the plan's (`scale`). Returns what the
    node script did (`created`, `updated`, `removed`, `replaced`, `project`)."""
    from mockyard.jenkins import scripts

    agents = list(plan.agents if agents is None else agents)
    ns = plan.namespace
    selector = f"app.kubernetes.io/name={agent_pods.APP}"
    if not agents:
        kubectl.run("delete", "deployment,secret", "-l", selector, "-n", ns,
                    "--ignore-not-found", "--wait=false", check=False)
        return {}
    script = agent_pods.sync_script(agent_pods.node_specs(agents), restore=restore)
    out = exec_jenkins(kubectl, plan, "POST", "/scriptText", script=script)
    if out is None:
        raise MockyardError("Jenkins: could not create the agents' nodes (the pod does not "
                            "answer)",
                            hint=f"`mockyard kubectl hub -- -n {ns} logs deploy/jenkins`")
    try:
        result = dict(scripts.parse_result(out, "agents-sync"))
    except scripts.ScriptError as e:
        raise MockyardError(f"Jenkins: creating the agents' nodes failed: {e}") from None
    secrets = {str(k): str(v) for k, v in (result.pop("secrets", None) or {}).items()}
    kubectl.apply(agent_pods.manifests(agents, secrets, namespace=ns,
                                       jenkins_image=jenkins_image(kubectl, plan),
                                       url=agent_url(plan), ca=plan.ca), server_side=True)
    want = {agent_pods.deployment_name(n) for a in agents for n in a.nodes}
    have = kubectl.get_json("deployments", "-l", selector, namespace=ns).get("items") or []
    for d in have:
        name = d["metadata"]["name"]
        if name not in want:
            kubectl.delete("deployment", name, namespace=ns)
    if result.get("replaced"):
        log.warning("jenkins: agent node(s) %s replace nodes of the same name that the "
                    "project's Configuration as Code declares", ", ".join(result["replaced"]))
    return result


def computers(kubectl: Kubectl, plan: JenkinsPlan) -> dict[str, agent_pods.NodeState]:
    raw = proxy_get(kubectl, "/computer/api/json", {"tree": agent_pods.COMPUTER_TREE},
                    namespace=plan.namespace, plan=plan)
    return agent_pods.node_states(raw)


def agent_pods_by_node(kubectl: Kubectl, plan: JenkinsPlan) -> dict[str, dict[str, Any]]:
    """The newest pod of each agent node."""
    items = kubectl.get_json("pods", "-l", f"app.kubernetes.io/name={agent_pods.APP}",
                             namespace=plan.namespace).get("items") or []
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(items, key=lambda p: str(p["metadata"].get("creationTimestamp"))):
        if not p["metadata"].get("deletionTimestamp"):
            out[str(p["metadata"]["labels"].get(agent_pods.NODE_LABEL))] = p
    return out


def pod_problem(pod: dict[str, Any] | None) -> tuple[str, str] | None:
    """(container, reason) when the pod cannot become an agent without a change: an image it
    cannot pull, a launcher that exits (no usable Java), a failed init container."""
    if pod is None:
        return None
    st = pod.get("status") or {}
    for c in [*(st.get("initContainerStatuses") or []), *(st.get("containerStatuses") or [])]:
        state = c.get("state") or {}
        waiting = (state.get("waiting") or {}).get("reason")
        if waiting in _POD_FATAL:
            msg = (state.get("waiting") or {}).get("message") or ""
            return str(c.get("name")), f"{waiting}{f': {msg}' if msg else ''}"
        term = state.get("terminated") or {}
        if c in (st.get("initContainerStatuses") or []) and term.get("exitCode") not in (None, 0):
            return str(c.get("name")), f"init container exited {term.get('exitCode')}"
    return None


def pod_log(kubectl: Kubectl, plan: JenkinsPlan, pod: str, container: str = "agent",
            lines: int = 15) -> str:
    res = kubectl.run("logs", pod, "-n", plan.namespace, "-c", container, f"--tail={lines}",
                      timeout=30, check=False)
    text = res.stdout.strip() if res.ok else ""
    if not text:
        prev = kubectl.run("logs", pod, "-n", plan.namespace, "-c", container, "--previous",
                           f"--tail={lines}", timeout=30, check=False)
        text = prev.stdout.strip() if prev.ok else (res.stderr or prev.stderr).strip()
    return text


def agent_of(plan: JenkinsPlan, node: str) -> AgentPlan | None:
    return next((a for a in plan.agents if node in a.nodes), None)


def wait_agents(kubectl: Kubectl, plan: JenkinsPlan, nodes: Sequence[str] | None = None, *,
                timeout: float = AGENT_TIMEOUT) -> dict[str, agent_pods.NodeState]:
    """Until every agent node is online; fails fast (naming the agent and its last log
    lines) when a pod cannot pull its image or its launcher exits."""
    want = list(nodes if nodes is not None else [n for a in plan.agents for n in a.nodes])
    deadline = time.monotonic() + timeout
    while True:
        states = computers(kubectl, plan)
        pending = [n for n in want if not (n in states and states[n].online)]
        if not pending:
            return states
        pods = agent_pods_by_node(kubectl, plan)
        late = time.monotonic() > deadline
        for n in pending:
            problem = pod_problem(pods.get(n))
            if problem is None and not late:
                continue
            a = agent_of(plan, n)
            pod = pods.get(n)
            why = states[n].offline_reason if n in states else ""
            container, reason = problem or (
                "agent", f"offline: {why} (`mockyard status`, check `disk`)"
                if why.startswith("Disk space") else "not connected")
            logs = pod_log(kubectl, plan, pod["metadata"]["name"], container) if pod else \
                "(no pod)"
            image = a.image if a else "?"
            hint = (f"declare {image} under images: and build or pin it (docs/topology.md, "
                    "Images); `mockyard status` names undeclared images"
                    if "Pull" in reason or "Image" in reason else
                    f"`mockyard kubectl hub -- -n {plan.namespace} logs "
                    f"deploy/{agent_pods.deployment_name(n)} --all-containers`")
            raise MockyardError(
                f"Jenkins agent {a.name if a else n} (node {n}, image {image}) did not connect"
                f"{f' in {timeout:g}s' if late and problem is None else ''}: {reason}; "
                f"last log lines of its {container} container:\n{logs or '(empty)'}",
                hint=hint)
        time.sleep(2.0)


def agent_tools(kubectl: Kubectl, plan: JenkinsPlan, node: str) -> dict[str, str]:
    """What the launcher found in the image (`java`, `user`, `found`, `missing`)."""
    res = kubectl.run("exec", f"deployment/{agent_pods.deployment_name(node)}", "-n",
                      plan.namespace, "-c", "agent", "--", "cat",
                      f"{agent_pods.RUNTIME_DIR}/tools", timeout=30, check=False)
    return agent_pods.parse_tools(res.stdout) if res.ok else {}


def agents_check(kubectl: Kubectl, plan: JenkinsPlan) -> Check | None:
    """`jenkins agents`: every node with its state, labels, executors, image and tools; the
    project's own (CasC) nodes, which have no pod behind them."""
    from mockyard.cluster.status import Check

    states = computers(kubectl, plan)
    project = sorted(n for n, s in states.items() if n != "built-in" and not s.mockyard)
    if not plan.agents and not project:
        return None
    level, parts = "ok", []
    for a in plan.agents:
        for n in a.nodes:
            s = states.get(n)
            tools = agent_tools(kubectl, plan, n) if s is not None and s.online else {}
            missing = set(tools.get("missing", "").split())
            found = tools.get("found", "").split()
            if s is None:
                state, level = "missing in Jenkins", "fail"
            elif s.temporarily_offline:
                state = f"marked offline ({s.offline_reason or 'no reason'})"
                level = "warn" if level == "ok" else level
            elif not s.online:
                state, level = "offline (not connected)", "fail"
            else:
                state = "online"
            line = (f"{n} {state}, labels {' '.join(a.labels) or '(none)'}, "
                    f"{a.executors} executor(s), {a.mode}, {a.image}")
            if tools:
                line += f", java {tools.get('java')}, tools {' '.join(found) or '(none)'}"
            if "git" in missing:
                line += "; no git: checkout scm fails"
                level = "warn" if level == "ok" else level
            parts.append(line)
    if project:
        parts.append(f"project node(s) from Configuration as Code without a pod: "
                     f"{', '.join(project)} ("
                     + ", ".join("online" if states[n].online else "offline" for n in project)
                     + "); give a node a pod by declaring a jenkins.agents entry of that name")
        level = "warn" if level == "ok" else level
    return Check("jenkins agents", level, "; ".join(parts))


class JenkinsComponent:
    name = NAME
    # After the emulators: their Services (and CoreDNS aliases) exist before Jenkins starts.
    after: tuple[str, ...] = ("emulators", "istio", "argo-rollouts")

    def check(self, profile: Profile) -> None:
        pin = profile.jenkins
        if pin is not None and pin.version != recipe_version():
            raise MockyardError(
                f"profile {profile.name!r} pins Jenkins {pin.version}, but the image recipe "
                f"builds {recipe_version()}",
                hint="the core, base image and top-level plugins are declared in "
                "src/mockyard/fetch/data/jenkins-plugins.yaml: change `core` and `image` there, "
                "run `mockyard lock update`, and set the profile's jenkins.version to match",
            )

    def images(self, profile: Profile) -> list[str]:
        return []  # built by the fetch recipe; the environment declares it to the proxy

    def _plan(self, ctx: ComponentContext) -> JenkinsPlan:
        plan = ctx.options.get(NAME)
        if not isinstance(plan, JenkinsPlan):
            raise MockyardError("jenkins: no plan in the component context (internal error)")
        return plan

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        cluster.kubectl.apply(manifests(self._plan(ctx)), server_side=True)

    def _rollout(self, k: Kubectl, plan: JenkinsPlan, timeout: float = 600) -> None:
        """`rollout status` in slices; between them, a Configuration as Code error in the
        log (Jenkins then never becomes ready) fails at once with the JCasC message."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            try:
                k.rollout_status(f"deployment/{DEPLOYMENT}", namespace=plan.namespace,
                                 timeout=max(min(15.0, left), 1.0))
                return
            except MockyardError as e:
                casc = startup_error(k, plan) if plan.casc else None
                if casc:
                    raise MockyardError(
                        f"Jenkins did not start: Configuration as Code failed: {casc}",
                        hint="fix the file under the topology's jenkins config `casc/`; "
                        + ("; ".join(plan.plugin_hints) or "an unknown key usually means its "
                           "plugin is missing: add it to jenkins.plugins")
                        + "; `mockyard kubectl hub -- -n "
                        f"{plan.namespace} logs deploy/jenkins` has the whole trace") from None
                if time.monotonic() > deadline:
                    raise MockyardError(
                        f"Jenkins did not become ready: {e.message}{low_disk_note(k, plan)}",
                        hint=f"`mockyard kubectl hub -- -n {plan.namespace} logs deploy/jenkins "
                        "--all-containers` (the init container waits for the emulator "
                        "hostnames)") from None

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        from mockyard.core.readiness import wait_until

        plan = self._plan(ctx)
        k = cluster.kubectl
        with timing.span("rollout", cluster=cluster.key):
            self._rollout(k, plan)
        last: JenkinsHealth = JenkinsHealth(up=False)

        def ok() -> bool:
            nonlocal last
            last = health(k, plan)
            return last.up and not last.failed and not last.missing_labels

        try:
            with timing.span("plugins active", cluster=cluster.key):
                wait_until(ok, timeout=120, interval=2.0, what="Jenkins plugins active")
        except MockyardError:
            raise MockyardError(
                f"Jenkins is up but pinned plugins are not active: {', '.join(last.failed)}"
                if last.up and last.failed else
                f"Jenkins's built-in node lacks label(s) {', '.join(last.missing_labels)}"
                if last.up else "Jenkins does not answer through the API server proxy",
                hint="a plugin that fails to load usually lacks a dependency: the lock's "
                "jenkins-plugin list must be the full closure (docs/jenkins.md)",
            ) from None
        if plan.config or plan.security:
            problems = config_problems(config_status(k, plan))
            if problems:
                raise MockyardError(f"Jenkins Job DSL seed(s) failed: {'; '.join(problems)}",
                                    hint="; ".join([
                                        "fix the seed under the jenkins config `jobs/` and run "
                                        "`mockyard wire` (re-runs the seeds without a restart)",
                                        *plan.plugin_hints]))
        # Agents: their nodes exist now (the settings script); the pods get the secrets.
        with timing.span("agents", cluster=cluster.key, count=len(plan.agents)):
            sync_agents(k, plan)
            if plan.agents:
                wait_agents(k, plan)
                for a in plan.agents:
                    for n in a.nodes:
                        tools = agent_tools(k, plan, n)
                        if "git" in tools.get("missing", "").split():
                            log.warning("jenkins agent %s (%s) has no git: `checkout scm` and "
                                        "git steps fail on it", n, a.image)
