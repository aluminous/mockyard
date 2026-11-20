"""Groovy scripts run through Jenkins's script console (`POST /scriptText`).

Global shared libraries, credentials and the baseline reset have no REST endpoint in the pinned
plugin set, so they go through the script console. User values are **never** interpolated into
Groovy source: every script receives one argument object as base64-encoded JSON, decoded by
the script itself. Each script prints exactly one result line, `MOCKYARD-RESULT <json>`; output
without it (a Groovy exception's stack trace, for example) is an error.

Each script also starts with `// mockyard-op: <name>`, so logs and the fake Jenkins used in unit
tests can tell them apart.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

RESULT_MARKER = "MOCKYARD-RESULT "


class ScriptError(RuntimeError):
    """A script-console script failed (its output is in the message)."""


def encode_args(args: Mapping[str, Any]) -> str:
    """JSON, then base64: only `[A-Za-z0-9+/=]`, safe inside a Groovy single-quoted string."""
    return base64.b64encode(json.dumps(dict(args), sort_keys=True).encode()).decode("ascii")


def decode_args(encoded: str) -> dict[str, Any]:
    return dict(json.loads(base64.b64decode(encoded)))


def op_of(script: str) -> str | None:
    first = script.lstrip().splitlines()[0] if script.strip() else ""
    return first.split(":", 1)[1].strip() if first.startswith("// mockyard-op:") else None


def args_of(script: str) -> dict[str, Any]:
    """The argument object embedded by `render` (for tests and logs)."""
    for line in script.splitlines():
        if line.startswith("def ARGS_B64 = '"):
            return decode_args(line.split("'")[1])
    return {}


_PRELUDE = """\
import groovy.json.JsonOutput
import groovy.json.JsonSlurper
import java.util.Base64
import jenkins.model.Jenkins
def ARGS_B64 = '{encoded}'
def args = new JsonSlurper().parseText(new String(Base64.getDecoder().decode(ARGS_B64), 'UTF-8'))
def emit = {{ result -> println('{marker}' + JsonOutput.toJson(result)) }}
"""


def render(op: str, body: str, args: Mapping[str, Any] | None = None) -> str:
    head = f"// mockyard-op: {op}\n"
    prelude = _PRELUDE.format(encoded=encode_args(args or {}), marker=RESULT_MARKER)
    return head + prelude + body


_GROOVY_ERROR = re.compile(
    r"^(?:Caught: )?(?:[A-Za-z_$][\w$]*\.)+[\w$]*(?:Exception|Error)\b.*"
    r"(?:\n\tat |\n.*startup failed)", re.MULTILINE)


def groovy_error(output: str) -> str | None:
    """The exception line of a script-console output that is a Groovy/Java stack trace (the
    script console answers 200 either way), or None."""
    m = _GROOVY_ERROR.search(output)
    return m.group(0).splitlines()[0] if m else None


def parse_result(output: str, op: str) -> Any:
    for line in reversed(output.splitlines()):
        if line.startswith(RESULT_MARKER):
            return json.loads(line[len(RESULT_MARKER) :])
    raise ScriptError(f"Jenkins script {op!r} failed:\n{output.strip()[-3000:] or '(no output)'}")


# -- libraries -------------------------------------------------------------------------------
_LIBRARY_INFO = """
def info = { lib ->
    def retriever = lib.retriever
    def scm = retriever.hasProperty('scm') ? retriever.scm : null
    [name: lib.name, repositoryUrl: (scm?.hasProperty('remote') ? scm.remote : null) ?: '',
     defaultVersion: lib.defaultVersion ?: '', implicit: lib.implicit,
     allowVersionOverride: lib.allowVersionOverride,
     includeInChangesets: lib.includeInChangesets,
     credentialsId: (scm?.hasProperty('credentialsId') ? scm.credentialsId : null) ?: '']
}
def globals = org.jenkinsci.plugins.workflow.libs.GlobalLibraries.get()
"""


def configure_library(name: str, repository_url: str, *, default_version: str = "main",
                      implicit: bool = False, allow_version_override: bool = True,
                      include_in_changesets: bool = False,
                      credentials_id: str | None = None) -> str:
    body = _LIBRARY_INFO + """
def source = new jenkins.plugins.git.GitSCMSource(args.repositoryUrl as String)
source.traits = [new jenkins.plugins.git.traits.BranchDiscoveryTrait(),
                 new jenkins.plugins.git.traits.TagDiscoveryTrait()]
if (args.credentialsId) { source.credentialsId = args.credentialsId as String }
def lib = new org.jenkinsci.plugins.workflow.libs.LibraryConfiguration(
    args.name as String, new org.jenkinsci.plugins.workflow.libs.SCMSourceRetriever(source))
lib.defaultVersion = args.defaultVersion as String
lib.implicit = args.implicit as boolean
lib.allowVersionOverride = args.allowVersionOverride as boolean
lib.includeInChangesets = args.includeInChangesets as boolean
globals.libraries = globals.libraries.findAll { it.name != args.name } + [lib]
globals.save()
emit(info(lib))
"""
    return render("configure-library", body, {
        "name": name, "repositoryUrl": repository_url, "defaultVersion": default_version,
        "implicit": implicit, "allowVersionOverride": allow_version_override,
        "includeInChangesets": include_in_changesets, "credentialsId": credentials_id or "",
    })


def list_libraries() -> str:
    return render("list-libraries", _LIBRARY_INFO + "emit(globals.libraries.collect(info))\n")


def remove_libraries(names: list[str] | None) -> str:
    """Remove the named libraries, or all of them (`None`); returns the removed names."""
    body = _LIBRARY_INFO + """
def drop = args.all ? globals.libraries : globals.libraries.findAll { it.name in args.names }
globals.libraries = globals.libraries.findAll { !(it in drop) }
globals.save()
emit(drop.collect { it.name })
"""
    return render("remove-libraries", body, {"all": names is None, "names": names or []})


@dataclass(frozen=True)
class Library:
    name: str
    repository_url: str
    default_version: str
    implicit: bool
    allow_version_override: bool
    include_in_changesets: bool
    credentials_id: str | None

    @classmethod
    def from_result(cls, raw: Mapping[str, Any]) -> Library:
        return cls(
            name=str(raw["name"]),
            repository_url=str(raw.get("repositoryUrl") or ""),
            default_version=str(raw.get("defaultVersion") or ""),
            implicit=bool(raw.get("implicit")),
            allow_version_override=bool(raw.get("allowVersionOverride")),
            include_in_changesets=bool(raw.get("includeInChangesets")),
            credentials_id=str(raw.get("credentialsId") or "") or None,
        )


# -- credentials -----------------------------------------------------------------------------
_CREDS = """
def store = com.cloudbees.plugins.credentials.SystemCredentialsProvider.getInstance().getStore()
def domain = com.cloudbees.plugins.credentials.domains.Domain.global()
"""


def create_username_password(credential_id: str, username: str, password: str, *,
                             description: str = "Created by Mockyard") -> str:
    body = _CREDS + """
def c = new com.cloudbees.plugins.credentials.impl.UsernamePasswordCredentialsImpl(
    com.cloudbees.plugins.credentials.CredentialsScope.GLOBAL, args.id as String,
    args.description as String, args.username as String, args.password as String)
def old = store.getCredentials(domain).find { it.id == args.id }
if (old) { store.updateCredentials(domain, old, c) } else { store.addCredentials(domain, c) }
emit([id: c.id, updated: old != null])
"""
    return render("create-credential", body, {
        "id": credential_id, "username": username, "password": password,
        "description": description,
    })


_UPSERT = """
def uber = Jenkins.get().pluginManager.uberClassLoader
def scope = com.cloudbees.plugins.credentials.CredentialsScope.GLOBAL
def upsert = { c ->
    def old = store.getCredentials(domain).find { it.id == c.id }
    if (old) { store.updateCredentials(domain, old, c) } else { store.addCredentials(domain, c) }
    emit([id: c.id, type: c.class.simpleName, updated: old != null])
}
"""


def create_secret_text(credential_id: str, secret: str, *,
                       description: str = "Created by Mockyard") -> str:
    body = _CREDS + _UPSERT + """
def cls = uber.loadClass('org.jenkinsci.plugins.plaincredentials.impl.StringCredentialsImpl')
upsert(cls.newInstance(scope, args.id as String, args.description as String,
                       hudson.util.Secret.fromString(args.secret as String)))
"""
    return render("create-secret-text", body, {"id": credential_id, "secret": secret,
                                               "description": description})


def create_secret_file(credential_id: str, file_name: str, content: bytes, *,
                       description: str = "Created by Mockyard") -> str:
    import base64 as b64

    body = _CREDS + _UPSERT + """
def cls = uber.loadClass('org.jenkinsci.plugins.plaincredentials.impl.FileCredentialsImpl')
def bytes = com.cloudbees.plugins.credentials.SecretBytes.fromBytes(
    Base64.getDecoder().decode(args.content as String))
upsert(cls.newInstance(scope, args.id as String, args.description as String,
                       args.fileName as String, bytes))
"""
    return render("create-secret-file", body, {
        "id": credential_id, "fileName": file_name, "description": description,
        "content": b64.b64encode(content).decode("ascii")})


def create_ssh_key(credential_id: str, username: str, private_key: str, *,
                   passphrase: str | None = None, description: str = "Created by Mockyard") -> str:
    body = _CREDS + _UPSERT + """
def cls = uber.loadClass('com.cloudbees.jenkins.plugins.sshcredentials.impl.BasicSSHUserPrivateKey')
def src = uber.loadClass(
    'com.cloudbees.jenkins.plugins.sshcredentials.impl.BasicSSHUserPrivateKey$DirectEntryPrivateKeySource')
upsert(cls.newInstance(scope, args.id as String, args.username as String,
                       src.newInstance(args.privateKey as String),
                       (args.passphrase ?: null) as String, args.description as String))
"""
    return render("create-ssh-key", body, {
        "id": credential_id, "username": username, "privateKey": private_key,
        "passphrase": passphrase or "", "description": description})


def list_credentials() -> str:
    body = _CREDS + """
emit(store.getCredentials(domain).collect { [id: it.id, type: it.class.simpleName,
    username: it.hasProperty('username') ? it.username : null] })
"""
    return render("list-credentials", body)


# -- global environment variables, executors -------------------------------------------------
_ENV = """
def j = Jenkins.get()
def props = j.globalNodeProperties
def envProp = props.get(hudson.slaves.EnvironmentVariablesNodeProperty)
"""


def set_global_env(values: Mapping[str, str | None]) -> str:
    """Set (or, with None, remove) global environment variables (Manage Jenkins > System >
    Environment variables); returns all of them."""
    body = _ENV + """
if (envProp == null) {
    envProp = new hudson.slaves.EnvironmentVariablesNodeProperty()
    props.add(envProp)
}
args.values.each { k, v ->
    if (v == null) { envProp.envVars.remove(k) } else { envProp.envVars.put(k, v as String) }
}
j.save()
emit(new TreeMap(envProp.envVars))
"""
    return render("set-global-env", body, {"values": dict(values)})


def set_executors(count: int) -> str:
    body = """
def j = Jenkins.get()
j.setNumExecutors(args.count as int)
j.save()
emit([executors: j.numExecutors])
"""
    return render("set-executors", body, {"count": int(count)})


# -- builds: restart from a stage, stage tags ------------------------------------------------
def restart_from_stage(job: str, number: int, stage: str) -> str:
    """Declarative "Restart from Stage": returns the new queue item id."""
    body = """
def run = Jenkins.get().getItemByFullName(args.job as String)?.getBuildByNumber(args.number as int)
if (run == null) { throw new IllegalArgumentException("no build ${args.job} #${args.number}") }
def action = run.getAction(
    org.jenkinsci.plugins.pipeline.modeldefinition.actions.RestartDeclarativePipelineAction)
if (action == null || !action.isRestartEnabled()) {
    throw new IllegalStateException("build ${args.job} #${args.number} cannot be restarted " +
                                    "from a stage (not a finished declarative build)")
}
if (!(args.stage in action.restartableStages)) {
    throw new IllegalArgumentException("stage '${args.stage}' is not restartable; " +
                                       "restartable: ${action.restartableStages}")
}
def item = action.run(args.stage as String)
emit([queue_id: item.id])
"""
    return render("restart-from-stage", body, {"job": job, "number": number, "stage": stage})


def stage_tags(job: str, number: int) -> str:
    """Stage name -> its `STAGE_STATUS` tag (declarative: SKIPPED_FOR_CONDITIONAL,
    SKIPPED_FOR_FAILURE, SKIPPED_FOR_RESTART, ...), for stages that carry one."""
    body = """
def run = Jenkins.get().getItemByFullName(args.job as String)?.getBuildByNumber(args.number as int)
def out = [:]
def exec = run?.execution
if (exec != null) {
    new org.jenkinsci.plugins.workflow.graphanalysis.DepthFirstScanner().allNodes(exec).each { n ->
        def tags = n.getAction(org.jenkinsci.plugins.workflow.actions.TagsAction)
        def s = tags?.getTagValue('STAGE_STATUS')
        if (s && n.getAction(org.jenkinsci.plugins.workflow.actions.LabelAction)) {
            out[n.displayName] = s
        }
    }
}
emit(out)
"""
    return render("stage-tags", body, {"job": job, "number": number})


# -- configuration: Configuration as Code, Mockyard's settings and seeds ---------------------
def reapply(*, casc: bool = True) -> str:
    """Configuration as Code again (when CASC_JENKINS_CONFIG is set), then Mockyard's settings
    script (init.groovy.d: executors, labels, URL, security, Job DSL seeds); returns the status
    the settings script wrote."""
    body = """
def j = Jenkins.get()
def asSystem = hudson.security.ACL.as2(hudson.security.ACL.SYSTEM2)  // as at startup
try {
    if (args.casc && System.getenv('CASC_JENKINS_CONFIG')) {
        j.pluginManager.uberClassLoader.loadClass('io.jenkins.plugins.casc.ConfigurationAsCode')
            .get().configure()
    }
    def init = new File(j.rootDir, 'init.groovy.d/mockyard.groovy')
    if (init.exists()) { evaluate(init) }
} finally {
    asSystem.close()
}
def status = new File(j.rootDir, 'mockyard-status.json')
emit(status.exists() ? new JsonSlurper().parse(status) : [:])
"""
    return render("reapply", body, {"casc": casc})


def remove_credentials(ids: list[str] | None) -> str:
    body = _CREDS + """
def drop = store.getCredentials(domain).findAll { args.all || it.id in args.ids }
drop.each { store.removeCredentials(domain, it) }
emit(drop.collect { it.id })
"""
    return render("remove-credentials", body, {"all": ids is None, "ids": ids or []})


# -- baseline, health ------------------------------------------------------------------------
def baseline(*, wait_seconds: float = 30.0) -> str:
    """Back to an empty Jenkins without a restart: cancel the queue, abort running builds,
    delete every top-level item, remove every global library and system credential."""
    body = _LIBRARY_INFO + _CREDS + """
def j = Jenkins.get()
j.queue.clear()
def busy = { j.computers.collectMany { c ->
    (c.executors + c.oneOffExecutors).findAll { it.busy } } }
busy().each { it.interrupt(hudson.model.Result.ABORTED) }
long deadline = System.currentTimeMillis() + (long) ((args.waitSeconds as double) * 1000)
while (busy() && System.currentTimeMillis() < deadline) { Thread.sleep(200) }
def jobs = j.items.collect { it.fullName }
def errors = []
j.items.each { item -> try { item.delete() } catch (e) { errors << "${item.fullName}: ${e}" } }
def libs = globals.libraries.collect { it.name }
globals.libraries = []
globals.save()
def creds = store.getCredentials(domain).collect { it }
creds.each { store.removeCredentials(domain, it) }
def envs = j.globalNodeProperties.getAll(hudson.slaves.EnvironmentVariablesNodeProperty)
envs.each { j.globalNodeProperties.remove(it) }
j.save()
emit([jobs: jobs, libraries: libs, credentials: creds.collect { it.id }, busy: busy().size(),
      env: envs.collectMany { it.envVars.keySet() as List },
      errors: errors.collect { it.toString() }])
"""
    return render("baseline", body, {"waitSeconds": wait_seconds})


def failed_plugins() -> str:
    body = """
emit(Jenkins.get().pluginManager.failedPlugins.collect {
    [name: it.name, cause: it.cause?.toString() ?: '']
})
"""
    return render("failed-plugins", body)
