# Jenkins in the hub

Jenkins stays **real** in Mockyard: Jenkinsfiles and shared libraries are themselves what the
owner tests. Everything around it is emulated: Jenkins clones from the GHES emulator and calls
project mocks by their production-like hostnames. The version follows the owner's production
Jenkins (2.479.1 LTS on Java 17); the plugins are a declared top-level list whose dependency
closure Mockyard resolves and pins (79 plugins, 72 MiB).

## Turning it on

Add a `jenkins:` section to the topology (the hub gets the `jenkins` component; listing
`components: [jenkins]` on the hub works too, with the defaults):

```yaml
schema: 1
name: jenkins-demo
clusters:
  hub: {profile: modern, roles: [hub]}
images: {source: curl-oci}
mounts: {mocks: mocks}
emulators: {config: config}
jenkins:
  hostnames: [jenkins.acme.test]   # in-cluster names besides `jenkins` (optional)
  executors: 2                     # built-in node executors (default 2)
  heap: 768m                       # JVM -Xmx (default 768m)
  memory_limit: 2Gi                # container limit (default 2Gi; 1.5Gi was OOM-killed)
  labels: [jenkins-slave]          # labels of the built-in node (default none; see below)
```

`examples/jenkins/` is a complete example shaped like the owner's setup: this topology, a GHES
config, the `inventory` mock, an application repository (`app/`) whose `Jenkinsfile` is two
lines (`@Library('example') _` and `examplePipeline(service: 'app', greeting: 'hello')`), and
the shared library `example` (`library/`) whose entrypoint `vars/examplePipeline.groovy` is a
declarative pipeline: `agent any`, `options { timestamps(); ansiColor('xterm') }`, a string
parameter, stages that check out, call the mock with `httpRequest` and parse the reply with
`readJSON`, record a JUnit result, archive artifacts, and `post { always {
node('jenkins-slave') { ... }; cleanWs() } }` (the topology sets `labels: [jenkins-slave]`). Two more fixtures keep the other styles covered: `app/ci/scripted.Jenkinsfile`
(scripted: `node`/`stage`/`sh 'curl ...'` and the library step `exampleGreeting`) and
`app/ci/fail.Jenkinsfile` (fails on purpose). Budget about 3.5 GiB of memory
for one hub with the emulators and Jenkins (Jenkins itself: about 750 MiB idle, 940 MiB after
declarative builds, heap about 215 MiB used of 768 MiB), and about 2.2 GB of disk in the VM (1995 and 2236 MiB from `up` to healthy with Jenkins idle, free before minus minimum free; builds were not run for that figure).

The section is a top-level key, like `emulators:`, because Jenkins has settings of its own and
is re-applied by every `up` (it is not part of the shape hash: adding or changing it never
forces a recreation).

## How it is deployed

| What | How |
|---|---|
| Image | `localhost/mockyard/jenkins:2.479.1-<hash>` (343 MiB compressed), built by the fetch recipe `jenkins` (docs/fetch.md) for the node's platform: stock `jenkins/jenkins:2.479.1-lts-jdk17` (pinned digest; the 2.479 line runs on Java 17 or 21, and its plain `2.479.1-lts` tag is the jdk17 image) plus one layer with the lock's `jenkins-plugin` files in `/usr/share/jenkins/ref/plugins`. No container build. |
| Loading | Built into the fetch cache under its tag; the registry proxy serves it to the hub's node only, which pulls it when the Jenkins pod first starts (343 MiB compressed, the largest image Mockyard runs: the rollout wait allows 600 s; the Jenkins component took 18.7 s and 19.1 s in `up` with the image in the host cache, the pull through the proxy and the pod's start included; `up` in total 64.5 s and 72.5 s on 2026-11-14). Any other image the pod asked for would be refused and reported by the `images` status check. |
| Workload | Deployment `mockyard-jenkins/jenkins` (Recreate, one replica), `JENKINS_HOME` on an emptyDir: every pod start is a fresh Jenkins. Memory request 1 GiB, limit 2 GiB. |
| JVM | `-Djenkins.install.runSetupWizard=false -Dhudson.model.UpdateCenter.never=true -Dhudson.model.DownloadService$Downloadable.defaultInterval=<max>` (no update-center or tool metadata downloads), `-Dsun.net.inetaddr.ttl=10 -Dsun.net.inetaddr.negative.ttl=0`, `-Xss512k -Xms256m -Xmx768m`. |
| Security | No authentication, unsecured authorization (test environment only; never expose it). CSRF protection stays on: the client handles crumbs. |
| Init | `init.groovy.d/mockyard.groovy` (ConfigMap `jenkins-init`): executors, quiet period 0, the root URL `http://<first production-like name>/`. A change rolls the pod (template annotation). |
| Names | Service `mockyard-jenkins/jenkins` on port 80 and 8080; CoreDNS aliases `jenkins` and every `hostnames` entry in the hub (same machinery as the emulator names). The namespace is not called `jenkins`: a namespace of that name would make the bare name `jenkins` answer NODATA in other namespaces (search expansion `jenkins.svc.cluster.local`). |
| DNS before start | Jenkins is installed after the emulators (component order), and an init container in its pod waits until every emulator hostname (GHES and its enterprise hostname, every mock hostname) resolves three times in a row. A JVM caches failed lookups, so it must never start before these names exist. |
| Readiness | Startup and readiness probes on `GET /api/json` (503 while Jenkins is loading). `up` then waits until every pinned plugin is installed and active. |

`mockyard status` adds two checks: `jenkins` (answers through the API server's Service proxy,
executors, URL) and `jenkins plugins` (`<n> plugin(s) active, 0 failed (79 pinned)`). The
plugins check is an **error** (status fails, `up` fails) when a pinned plugin failed to load
(inactive), is missing, or any installed plugin has a required dependency that is not installed
and active (`git needs git-client`). The hub's probe checks also connect to
`jenkins:80` and each Jenkins hostname.

From the host, the yard cluster backend opens a second supervised port-forward to
`deployment/jenkins` (local port 8080 when free). By hand:
`mockyard kubectl hub -- -n mockyard-jenkins port-forward deploy/jenkins 8080` and open
`http://127.0.0.1:8080/`.

## The plugin set and how to change it

The set is **declared** as top-level plugins in `src/mockyard/fetch/data/jenkins-plugins.yaml`,
next to the Jenkins `core` (2.479.1) and its base `image`; the profiles' `jenkins.version`
must equal `core` (the component refuses a mismatch). The declared list is the owner's core
list (Pipeline: Declarative, Basic Steps, Groovy, Input Step, Credentials Binding, Timestamper,
AnsiColor, Workspace Cleanup, JUnit, Git, Pipeline: SCM Step, Pipeline Utility Steps, HTTP
Request, Docker Pipeline, JDK Tool, NodeJS, Hidden Parameter, Pipeline: Shared Groovy
Libraries), the cheap ones from their broader list (Durable Task, Pipeline: Build Step, Script
Security, Docker Commons) and what Mockyard itself relies on (Pipeline: Job, Nodes and
Processes, Stage Step, Credentials). Left out on purpose: the GitHub plugins (the owner's API,
not Jenkins, talks to the Checks API), Blue Ocean, Kubernetes, Email Extension and Gradle;
none of them is a required dependency of the declared list.

`mockyard lock update` **resolves** the closure (`mockyard.fetch.jenkins_plugins`):

* The catalog is the update site's `plugin-versions.json` (every release of every plugin with
  `requiredCore`, dependencies, URL and sha256), fetched through the project's `Fetcher`. Its
  sha256 is recorded in the lock as file `jenkins-plugin-versions`, so later `lock update`s
  re-resolve from the same cached document (deterministic, offline-capable); `lock update
  --refresh` fetches the current one. (The per-core update centres, `dynamic-stable-<core>`,
  no longer exist for 2.479.1: the update site redirects that core to a newer line.)
* For each plugin: the newest release whose `requiredCore` is not newer than the core and whose
  required dependencies can be satisfied; then the same for every required dependency.
  Optional dependencies are followed only when the plugin is in the closure anyway, and their
  minimum version is then checked too. A plugin with no compatible release, a pin that needs a
  newer core, or an unsatisfiable minimum fails with a message naming the plugin and versions.
* Every resolved plugin is downloaded (sha256 verified) and written to the lock as a
  `purpose: jenkins-plugin` file with version, URL, sha256 and size, replacing the previous
  set; the Jenkins base image entry is replaced too. The image recipe builds from the lock only.

Adding a plugin is one line in `jenkins-plugins.yaml` (`- name`, or `- name: version` to pin
a release) and `mockyard lock update`. A new set gives a new image tag (the tag hashes the
plugin list), so the next `up` loads it and rolls the pod. Review the result with

```sh
mockyard lock jenkins-plugins            # tree per top-level plugin, versions, sizes, total
mockyard lock jenkins-plugins --json     # plus required_by for every plugin
```

The packaged lock (`src/mockyard/fetch/data/default.lock.yaml`) holds 79 plugins, 72.4 MiB.
Plugins that came in as dependencies include `checks-api` (from JUnit; inert without a
publisher), `config-file-provider` and `token-macro` (from NodeJS and Git), `matrix-project`
and `resource-disposer` (from Workspace Cleanup), `authentication-tokens` (Docker), and API
library plugins (Jackson, jQuery, ECharts, Bootstrap, ...). Nothing heavy came in.

What the set means for Jenkinsfiles:

* Declarative (`pipeline { agent any ... }`) and scripted pipelines both work, including the
  owner's shape: a library entrypoint that is a declarative pipeline, with a `node` call inside
  `post`. Declarative validates `node` strictly: a bare `node { ... }` fails to compile with
  `Missing required parameter: "label"` (verified live; scripted Jenkinsfiles accept the bare
  form), so give a label: `node('') { ... }` means any node, a named label needs `labels`.
* Steps include `httpRequest`, `readJSON`/`writeJSON`/`readYaml`/`findFiles`/`zip`, `junit`,
  `timestamps()`/`ansiColor()` (as `options` or wrappers), `cleanWs`, `input`,
  `withCredentials`, `build`, `nodejs`/`tool` (tool installations still need configuring),
  `docker.*` (Docker Pipeline is installed, but there is no Docker daemon: see Limits), plus
  the basic steps (`sh`, `echo`, `dir`, `stash`, `retry`, `timeout`, `archiveArtifacts`, ...).
* Builds run on the built-in node (no agents; `agent any` uses it); `executors` bounds
  concurrency, and a `node { }` inside `post` needs a second free executor (default 2).
* Pipelines from SCM run in the Groovy sandbox; global shared libraries are trusted.

**Node labels.** The harness has one node, the built-in one, so a `node('<label>')` step or an
`agent { label '<label>' }` waits for a node with that label forever. `jenkins.labels` in the
topology gives the built-in node labels, so those calls run there. The owner's library, for
example, falls back to `node('jenkins-slave') { ... }` when the pipeline's original agent is
offline:

```yaml
jenkins:
  labels: [jenkins-slave]
```

The labels are set by the `init.groovy.d` script on every Jenkins start (so they survive a
Jenkins restart within the environment; changing them rolls the pod). `status` lists the
built-in node's labels in the `jenkins` check and fails when a configured one is missing; `up`
waits for them. A build stuck on a label no node has is reported as `JenkinsBuildStuck` by
`run()` and `wait_for_build()` when they time out, naming the label and this setting, instead
of a bare timeout. They read it from the queue: a waiting `node` step is a queue item `part of
<job> #<n>` whose reason says "‘Jenkins’ doesn’t have label ‘x’" at once, while the console
shows only `[Pipeline] node` for minutes (Jenkins 2.479.1; "There are no nodes with the label
‘x’" in the console or queue is recognised too).

**Guard against silent no-ops.** A step or syntax whose plugin is missing must never pass
unnoticed. With 2.426.1 and no Pipeline: Declarative, `pipeline { }` resolved to an unrelated
symbol and the build ended `SUCCESS` with an empty log. Now: the status/`up` plugin check above
fails on plugins that did not load or lack dependencies, and the facade's `run()` and
`wait_for_build()` inspect the console (`mockyard.jenkins.diagnose`): a `No such DSL method`,
`Invalid option type`, `No signature of method: WorkflowScript.x()` error, or a SUCCESS build
that ran no step at all, raises `JenkinsBuildSuspicious` (even when the result is the expected
one) or adds the hint to `JenkinsBuildFailed`, naming the plugin that usually provides the step
(`httpRequest` -> `http_request`). Pass `check_console=False` to accept such a build.

## The client: `mockyard.jenkins`

`JenkinsClient(base_url, timeout=30, transport=None, auth=None)`, httpx-based and typed:

| Area | Methods |
|---|---|
| Health | `info()`, `version()`, `plugins()`, `failed_plugins()` |
| Jobs | `jobs(recursive=True)` -> `JobSummary(name, full_name, url, cls, kind)`, `job(name)`, `exists`, `create_job(name, xml, update=True)` (in its folder for `folder/name`; updates an existing job), `update_job`, `delete_job`, `config_xml`, `inspect(name)` -> `JobConfig`, `create_branch_job(name, BranchJob)` |
| Builds | `trigger(job, parameters=None)` -> queue id (a parameterized job without values uses its defaults; unknown parameters are refused), `wait_queue(id)` -> build number (raises `QueueItemCancelled`, `JenkinsTimeout`), `build(job, n)` -> `BuildInfo` (result, building, duration, parameters, causes, artifacts, Git revisions and remote URLs), `wait_build`, `build_numbers`, `latest_build_number`, `console`, `artifact(job, n, path)`, `stop_build`, `cancel_queue_item` |
| Libraries | `configure_library(name, url, default_version="main", implicit=False, allow_version_override=True, include_in_changesets=False, credentials_id=None)` -> `Library`, `libraries()`, `remove_library`, `remove_all_libraries` |
| Credentials | `create_username_password(id, username, password)` (global, system store), `credentials()`, `remove_credentials(ids or None)` |
| Baseline | `baseline()`: cancel the queue, abort running builds, delete every top-level item, remove every global library and system credential, without a restart |
| Scripts | `script(groovy)`, `run_script(text)` for `mockyard.jenkins.scripts` scripts |

Job builders and readers (`mockyard.jenkins.jobs`): `BranchJob(repository_url, branch,
script_path="Jenkinsfile", credentials_id=None, parameters={}, lightweight=True).to_xml()` is a
Pipeline job, "Pipeline script from SCM" with the Git SCM on one URL and branch spec
`*/<branch>`; `inline_pipeline_xml(script)`; `parse_job_config(xml)` -> `JobConfig(kind,
definition, repository_urls, branches, branch_specs, script_path, credentials_ids, parameters,
lightweight, disabled)`, which also reads freestyle and multibranch configs.

Details that matter: nested job names are quoted per segment (`team/my job` ->
`/job/team/job/my%20job`); the CSRF crumb is fetched once (it is bound to the session cookie the
client keeps) and refreshed once when Jenkins rejects it; a Jenkins without a crumb issuer
(404) is used without one. Libraries and credentials have no REST API in this plugin set, so
they go through the script console: each script receives its arguments as base64-encoded JSON
(never interpolated into Groovy) and prints one `MOCKYARD-RESULT <json>` line; anything else
(a Groovy stack trace) raises `ScriptError`.

## The facade: `yard.jenkins`

Cluster backend only; elsewhere `yard.jenkins` raises `JenkinsUnavailable` (a
`NotYetAvailable`) naming what is missing.

```python
def test_release_branch_builds(yard):
    gh, jk = yard.github, yard.jenkins
    gh.create_repo("acme/jenkins-library", "examples/jenkins/library")
    gh.create_repo("acme/app", "examples/jenkins/app")
    gh.create_branch("acme/app", "release")
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "release", parameters={"GREETING": "hello"})
    build = jk.run(job, parameters={"GREETING": "hi"})   # the declarative library pipeline
    assert "EXAMPLE_LIBRARY says hi" in build.console
    assert b"branch=origin/release" in build.artifact("build-info.txt")
    assert build.test_report()["passCount"] == 2
    [call] = yard.mocks.service("inventory").requests(method="GET", path="/items")
```

| Method | What |
|---|---|
| `run(job, parameters=None, timeout=300, expected_result="SUCCESS", check_console=True)` | trigger, resolve the queue item, wait, report; a different result raises `JenkinsBuildFailed` (an `AssertionError`) with the console tail; `expected_result=None` checks nothing; a missing step or a build that ran nothing raises `JenkinsBuildSuspicious` (see the guard above); a timeout while waiting for a label no node has raises `JenkinsBuildStuck` (see Node labels) |
| `wait_for_build(job, after=None, timeout=300, expected_result="SUCCESS")` | the first build numbered above `after` (builds started by someone else: the application under test, a webhook); with `after=None` the latest |
| `latest_build_number(job)`, `build(job, n)` | baseline for `after=`; an existing build |
| `create_branch_job(repo, branch, name=None, script_path="Jenkinsfile", parameters=None, credentials_id=None, lightweight=True)` | returns the job name (default `<repo name>-<branch>`); `repo` is `owner/name` (the GHES emulator's in-cluster clone URL, `http://ghes.acme.test/acme/app.git`) or a URL |
| `create_job(name, xml)`, `delete_job(name)` | any config XML |
| `list_jobs()`, `jobs()`, `wait_for_job(name)` | full names; summaries; until it exists |
| `inspect_job(name)`, `assert_job(name, repository_url=, branch=, script_path=)` | read back the stored config |
| `configure_library(name, repo, default_version="main", implicit=False, credentials_id=None)`, `list_libraries()`, `remove_library(name)` | global shared libraries |
| `create_credential(id, username, password)` | username/password for private repositories (e.g. a GHES user and token) |
| `client`, `url` | the `JenkinsClient`, the port-forward URL |

`JenkinsBuild`: `job`, `number`, `result`, `parameters`, `duration`, `revisions` (Git SHAs),
`console` (text), `console_tail()`, `artifacts()` (relative paths), `artifact(path)` (bytes),
`test_report()` (JUnit `passCount`/`failCount`/`skipCount` and suites, or None), `refresh()`,
`info` (`BuildInfo`).

Lifecycle: jobs, libraries and credentials created through the facade are removed when the
test ends; every reset (before each test, and `yard.reset()`) first brings Jenkins back to its
baseline (no jobs, libraries or credentials; queue cancelled, running builds aborted) without a
restart. When a test fails, the console of every build it started or observed is saved under
`artifacts/mockyard/<test id>/jenkins/<job>/<n>.log` with the other failure artifacts.

## In the state folder

After each build the facade starts or observes, it reports two entities to control (source
`jenkins`, events `jenkins.build.completed` and `jenkins.job.updated`), so Jenkins activity is
in the same journal, timeline and files as GHES and the mocks:

```
state/jenkins/jobs/<job>.yaml             kind, repository, branch, script_path, parameters, last_build
state/jenkins/jobs/<job>/builds/<n>.yaml  result, duration_ms, parameters, causes, revisions,
                                          remote_urls, artifacts, console_tail (last 40 lines)
```

Builds nobody waited for through the facade are not reported (Jenkins is not polled).

## Limits

* No agents: everything runs on the built-in node. `agent { docker ... }`,
  `docker.image(...).inside`, `docker.build` fail (Docker Pipeline is installed, but the Jenkins
  pod has no Docker daemon or CLI); `agent { kubernetes ... }` and `podTemplate` are not
  available (no Kubernetes plugin). `agent { label 'x' }` and `node('x')` wait forever unless
  `jenkins.labels` gives the built-in node that label. An agent actually going offline cannot
  be emulated: with `labels` the fallback branch of a library like the owner's (run on
  `jenkins-slave` when the original agent is offline) only runs if the library decides to
  take it, and both the original agent and the fallback are the same built-in node.
* `tool`/`nodejs`/`jdk` steps need tool installations, which Mockyard does not configure; the
  image's own Java 17 is on PATH, Node.js is not.
* No multibranch helper: `workflow-multibranch` is installed and `create_job` with a
  multibranch config works, but the facade only builds per-branch Pipeline jobs.
* Credentials: username/password in the system store only (no SSH keys, no folder stores, no
  secret text helpers); used by the Git SCM and libraries (tested), `withCredentials` should
  work with them (not tested). The GHES emulator accepts any credentials and Jenkins's git
  answers its 401 challenge with empty ones, so a private repository also clones without a
  credential (as the emulator's default user): check the identity in the `ghes.git.request`
  events (`identity.login`, `identity.matched == "token"`) when that matters.
* No GitHub integration plugins (no commit statuses or Checks from Jenkins), no Blue Ocean, no
  email; no webhooks or SCM polling are configured: builds start through the API (or whatever
  the application under test calls).
* Jenkins 2.479.1 and these plugin versions may have published security advisories; they are
  kept for fidelity with production. The instance is unauthenticated: keep it inside the test
  cluster.
