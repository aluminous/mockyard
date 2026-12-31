# Jenkins in the hub

Jenkins stays **real** in Mockyard: Jenkinsfiles, shared libraries and the controller's own
configuration are themselves what the owner tests. Everything around it is emulated: Jenkins
clones from the GHES emulator and calls project mocks by their production-like hostnames. The
version follows the owner's production Jenkins (2.479.1 LTS on Java 17).

A project defines its Jenkins the way it would in production, as code:

1. **Plugins**: Mockyard's default set (87 plugins, 79 MiB) plus the project's own additions
   (`jenkins.plugins`, or the `plugins.txt` it already has), resolved and pinned in the
   project's lock.
2. **Configuration as Code** (JCasC): `casc/*.yaml` in the project's Jenkins folder:
   credentials, global libraries, tools, security, global settings.
3. **Job DSL**: `jobs/*.groovy` seeds in the same folder: the jobs, folders and multibranch
   projects. Declared jobs exist from the start, survive `yard.reset()` and Jenkins restarts.
4. **Tests** run builds through `yard.jenkins`: trigger, answer `input`, read stages, restart
   from a stage, stop, read consoles and artifacts.

## A project as code

The workflow page is `mockyard docs workflows/jenkins-project`; `examples/jenkins/project/` is
a complete project (plugins, CasC, seeds, secrets, users, a GHES webhook that builds a job).
`examples/jenkins/` is the plain variant: jobs and libraries created by the tests.

```yaml
jenkins:
  hostnames: [jenkins.acme.test]
  labels: [jenkins-slave]
  plugins: [generic-webhook-trigger, {name: matrix-auth, version: 3.2.6}]
  plugins_file: jenkins/plugins.txt    # name[:version] per line, added too
  config: jenkins                      # casc/*.yaml, jobs/*.groovy, secrets/<NAME>
  secrets: ~/.config/acme/jenkins      # optional, outside the repository: secrets/<NAME>
  env: {GHES_API: "${ghes.api_url}"}   # container environment, ${NAME} in CasC
  security:                            # optional: Jenkins's own users, matrix permissions
    users:
      - {name: alice, admin: true}
      - {name: release-bot, permissions: [Overall/Read, Job/Read, Job/Build]}
```

Every key is in docs/topology.md ("Jenkins"). `jenkins.config` defaults to
`<emulators.config>/jenkins` when that folder exists, so `config/jenkins/casc/*.yaml` and
`config/jenkins/jobs/*.groovy` next to `config/ghes.yaml` work without the key.

Budget about 3.5 GiB of memory for one hub with the emulators and Jenkins (Jenkins itself:
about 750 MiB idle, 940 MiB after declarative builds, heap about 215 MiB used of 768 MiB;
`mockyard doctor` counts 717 MiB for the cluster, 700 for the emulators and the 2 GiB limit
for Jenkins), and about 2.2 GB of disk in the VM.

The `jenkins:` section is a top-level key, like `emulators:`, because Jenkins has settings of
its own and is re-applied by every `up` (it is not part of the shape hash: adding or changing
it never forces a recreation).

## Plugins

### The default set

Declared as top-level plugins in `src/mockyard/fetch/data/jenkins-plugins.yaml`, next to the
Jenkins `core` (2.479.1) and its base `image`; the profiles' `jenkins.version` must equal
`core` (the component refuses a mismatch). The declared list is the owner's core list
(Pipeline: Declarative, Basic Steps, Groovy, Input Step, Credentials Binding, Timestamper,
AnsiColor, Workspace Cleanup, JUnit, Git, Pipeline: SCM Step, Pipeline Utility Steps, HTTP
Request, Docker Pipeline, JDK Tool, NodeJS, Hidden Parameter, Pipeline: Shared Groovy
Libraries), the cheap ones from their broader list (Durable Task, Pipeline: Build Step, Script
Security, Docker Commons), what Mockyard itself relies on (Pipeline: Job, Nodes and Processes,
Stage Step, Credentials) and what every CI project needs: **Configuration as Code, Job DSL,
Lockable Resources (`lock`), Pipeline: Stage View and its REST API (`wfapi`)**.

The packaged lock holds the closure: 87 plugins, 79.1 MiB (it was 79 plugins, 72.5 MiB before
the last five; they brought `data-tables-api`, `pipeline-graph-analysis` and `prism-api` as
dependencies). Other plugins that came in as dependencies include `checks-api` (from JUnit;
inert without a publisher), `config-file-provider`, `token-macro`, `plain-credentials`,
`ssh-credentials`, `cloudbees-folder`, `matrix-project`, `branch-api` and
`workflow-multibranch`, and API library plugins (Jackson, jQuery, ECharts, Bootstrap, ...).

Left out on purpose, as per-project choices: the GitHub plugins (`github`,
`github-branch-source`: the owner's API, not Jenkins, talks to the Checks API),
`generic-webhook-trigger` and `matrix-auth`; also Blue Ocean, Kubernetes, Email Extension and
Gradle. Each of the four resolves and loads as a project addition (tested).

### Adding plugins to a project

`jenkins.plugins` entries are `name`, `name:version` or `{name, version}`; `plugins_file` is a
plugin manager `plugins.txt` (`name[:version]` per line, `#` comments, `latest` meaning
unpinned). Both may be used; the same plugin with two different versions is an error.

```sh
mockyard lock update -f mockyard.yaml        # resolves the additions, pins them in mockyard.lock.yaml
mockyard lock jenkins-plugins -f mockyard.yaml   # the effective closure as a tree (offline)
mockyard up -f mockyard.yaml
```

* **Resolution** (`mockyard.fetch.jenkins_plugins`): the effective request is the default list
  plus the additions. Every plugin of the packaged default closure **keeps its version**
  unless the project pins it; for every other plugin the newest release whose `requiredCore`
  is not newer than 2.479.1 and whose dependencies are satisfiable *with those pins*. An
  unpinned addition therefore adapts to the default set (an older release when the newest
  needs a newer default plugin); it never moves the default set.
* **Conflicts**: a project pin of a plugin that is in the default closure replaces the
  default's pin, if every other plugin's minimum still holds; otherwise `lock update` refuses,
  naming both sides: `no release of Jenkins plugin docker-commons compatible with Jenkins
  2.479.1 has satisfiable dependencies: 457.v0f62a_94f11a_3 needs credentials-binding >=
  687.v619cb_15e923f, the request pins credentials-binding 681.vf91669a_32e45`. A pinned
  addition that needs a newer default plugin is refused the same way (`... Mockyard's default
  set pins scm-api 690...`). Remove the pin (or pin a release that fits).
* **Incompatible with the core**: refused at lock time: `Jenkins plugin gwt 9.0 requires
  Jenkins 2.600 or newer; the core is 2.479.1`, or `every release of Jenkins plugin x requires
  a newer core than 2.479.1 (the oldest, 1.0, needs 2.500)`. An unknown name: `Jenkins plugin
  'x' is not on the update site`.
* **The lock**: the closure goes into the project's lock (`<topology>.lock.yaml`) as
  `jenkins-plugin` files with version, URL, sha256 and size, plus a `jenkins:` section with
  the effective request (`requested`), the project's `added` plugins, every plugin's
  dependency edges (`requires`) and the sha256 of the catalog document that resolved it.
* **Stale lock**: `up`, `fetch -f`, `lock verify -f`, `bundle export -f` and the image build
  refuse a lock whose `requested` no longer matches the topology, or whose default-set
  versions differ from the packaged ones (after a Mockyard upgrade): `the lock ... does not
  hold this topology's Jenkins plugins (jenkins.plugins: ...): the requested plugins changed
  since the lock was written: added gwt`, with the hint to run `mockyard lock update -f`.
  `mockyard doctor -f` reports the same as its `jenkins plugins` check. Without additions a
  topology always uses the packaged closure (its lock's plugin entries are rewritten by the
  next `lock update -f`).
* **Image**: the Jenkins image is built from the effective closure; its tag hashes the
  plugin list (name, version, sha256), so another set is another image, and the next `up` or
  `wire` loads it and rolls the pod.
* **Offline and bundles**: the plugins are lock files like any other: `fetch -f`, `bundle
  export -f` and `up --offline` cover them (docs/offline.md).

### The catalog, and why read-only commands need no network

The catalog is the update site's `plugin-versions.json` (every release of every plugin, with
`requiredCore`, dependencies, URL and sha256; about 25 MB). Upstream replaces it every few
hours, so a pinned sha256 of it can never be downloaded again: locks written before the
`jenkins:` section listed it as a file, and `lock update`, `lock jenkins-plugins` and even
`fetch` failed with `digest mismatch for Jenkins plugin-versions.json` on a machine whose
cache lacked that exact document (also for topologies without Jenkins). Now:

* `lock update` reads the catalog **only** when the request changed (or with `--refresh`),
  and only for a topology with Jenkins and additions (`-f`) or for the packaged default list
  (without `-f`); a current lock is left alone, offline too.
* When it is needed, the document the lock recorded is used if the cache has it; otherwise
  the current one is fetched (with the default set pinned, a newer document changes nothing
  that is already locked). Offline and not cached: `offline: the Jenkins plugin catalog ...
  is not in the cache`.
* `lock jenkins-plugins` (and `-f`) prints the tree from the lock alone; `fetch`, `verify`
  and bundles ignore the old catalog file entry of an older lock.
* Plugins download six at a time with a progress line each (`jenkins plugins: 58/87
  configuration-as-code ... (1.0 MB, 4.1s)`), and `up`'s prefetch downloads files six at a
  time with `prefetch: 12/118 ...` lines and one line per image downloaded.

Changing the **default** set is for Mockyard itself: one line in `jenkins-plugins.yaml`, then
`mockyard lock update --lock src/mockyard/fetch/data/default.lock.yaml` (uses the cached
catalog of the last resolution, so existing versions stay; `--refresh` re-resolves everything
against the current catalog).

## Configuration as Code

The project's Jenkins folder (`jenkins.config`) is mirrored into the environment's share
folder by `up`, `wire` and `mockyard config push`, and mounted read-only at
`/mockyard/jenkins` in the Jenkins pod:

| In the folder | Becomes |
|---|---|
| `casc/*.yaml` (also nested) | `CASC_JENKINS_CONFIG=/mockyard/jenkins/casc`: applied when Jenkins starts, by the Configuration as Code plugin |
| `jobs/*.groovy` | Job DSL seeds (next section) |
| `secrets/<NAME>` | `SECRETS=/mockyard/jenkins/secrets`: each file's content is `${NAME}` in CasC |
| anything else | readable by seeds (`readFileFromWorkspace('jobs/x.Jenkinsfile')`) and CasC (`${readFile:${MOCKYARD_JENKINS_CONFIG}/x}`) |

**When it is applied.** At every Jenkins start (so a restarted pod is configured again: its
`JENKINS_HOME` is an emptyDir), again after every `yard.reset()` (after the baseline wiped
jobs and credentials), and in place, without a restart, when `mockyard wire`, `mockyard up` on
a running environment or `mockyard config push` finds a changed file (CasC reload, then
Mockyard's settings, then the seeds). Turning CasC or secrets on or off (the first file in
`casc/`) changes the pod's environment and rolls it: on `up` and `wire`, not on `config push`.

**Settings in the topology** (`jenkins.security`, `executors`, `labels`, `env`, `hostnames`,
`agents`) are not files of the folder: they are part of the Jenkins manifests. `up` applies
the manifests every time; `wire` applies them when they differ from the ones it recorded
(`jenkins_applied` in `env.json`) and waits for Jenkins. A changed init script, user list or
container environment restarts the pod, which is a clean Jenkins again (no build history).
`mockyard config push` does not apply them.

**Precedence.** Mockyard's settings script runs after CasC (init.groovy.d) every time, and
Mockyard owns these keys: the built-in node's **executors** (`jenkins.executors`), its
**mode** (`NORMAL`, so `agent any` runs there), its **labels** (`jenkins.labels` are added to
CasC's `labelString`), the **quiet period** (0) and the **root URL** (the first
`jenkins.hostnames` entry). Everything else is the project's: a CasC file that sets
`numExecutors: 0` or `mode: EXCLUSIVE` (production controllers do) still gets a usable built-in
node, and a `location.url` of the production name is replaced by the in-cluster one. Security
is the project's too unless the topology sets `jenkins.security` (then the topology wins;
"Security").

**Values and secrets** (no secrets in the topology):

* `${MOCKYARD_*}`: Mockyard's values in the container's environment: `MOCKYARD_GHES_URL`,
  `MOCKYARD_GHES_API_URL`, `MOCKYARD_GHES_HOSTNAME`, `MOCKYARD_SPINNAKER_URL` (when the
  emulator runs), `MOCKYARD_CONTROL_URL`, `MOCKYARD_MOCKS_<NAME>_URL` / `_HOST` per project
  mock, `MOCKYARD_JENKINS_URL`, `MOCKYARD_JENKINS_CONFIG`. No tokens.
* `jenkins.env`: the project's own variables; values may use the `${...}` variables of
  `hub_setup` (`${ghes.api_url}`, `${mocks.inventory.url}`, `${jenkins.url}`, ...).
* `secrets/<NAME>` in the Jenkins folder for test values that may be committed (a GHES user
  token from `ghes.yaml`, a fake registry password), or `jenkins.secrets: <folder>` for a
  folder outside the repository (its files are added as `secrets/<NAME>`); `${NAME}` resolves
  to the file's content, `${readFile:${SECRETS}/app.pem}` reads a key file.
* A GHES credential: the emulator's users and their tokens are test data in `ghes.yaml`; put
  the token in `secrets/` and use a `usernamePassword` credential (Jenkins's git answers the
  emulator's 401 challenge with it; the emulator records the identity per request). An App's
  installation token expires after an hour, so tests mint one when they need it
  (`yard.github` minting) and store it with `yard.jenkins.create_credential`. The `gitHubApp`
  credential type (JWT minting by Jenkins) needs `github-branch-source` as a project plugin
  and the App's private key in `secrets/`.

**Errors surface.** A CasC error stops Jenkins from starting; `up` (and `status`) read the
Jenkins log and fail at once with the JCasC message instead of waiting out the rollout:
`Jenkins did not start: Configuration as Code failed:
io.jenkins.plugins.casc.UnknownAttributesException: credentials: Invalid configuration
elements for type: ... : gitHubApp.`, with the hint that an unknown key usually means its
plugin is missing. A reload by `wire` that fails raises `Jenkins: re-applying the
configuration failed: <JCasC message>` and leaves the previous configuration in place. Next to
these errors, and to a failing seed's, a hint names the file, the key and the plugin for keys
whose plugin is not in the set (`gitHubApp`, `projectMatrix`, `genericTrigger`,
`sshHostKeyVerificationStrategy`, ...). Leave
`jobs:` out of the CasC files: Mockyard runs `jobs/*.groovy` itself (a `jobs: - file:` with a
production path fails as a missing file).

## Job DSL

Every `jobs/*.groovy` (sorted by name) is run by Mockyard's settings script with the Job DSL
plugin, at every start, after every reset and on `wire` after a change: declared jobs,
folders and multibranch projects exist before the first test, come back after `yard.reset()`
(with no builds: the reset wipes every job, then re-runs the seeds), and survive a Jenkins
restart. Jobs a test creates through `yard.jenkins` are removed at the end of the test; jobs
created any other way are removed by the next reset.

* Environment variables are script variables (`remote("${MOCKYARD_GHES_URL}/acme/app.git")`);
  the seed's workspace is the Jenkins folder (`readFileFromWorkspace('jobs/x.Jenkinsfile')`).
* **Script security**: seeds are trusted (no sandbox, no script approval), like CasC itself:
  they are the project's own files, run as the system. The pipelines they define run as
  usual: inline `cps { sandbox(true) }` scripts and Pipelines from SCM in the Groovy sandbox,
  global libraries trusted. `security.globalJobDslSecurityConfiguration` only affects seed
  *jobs*, which Mockyard does not use.
* A failing seed does not stop the others: `up` fails with `Jenkins Job DSL seed(s) failed:
  jobs/x.groovy: javaposse.jobdsl.dsl.DslException: ...` and `status` shows it in the
  `jenkins config` check (`$JENKINS_HOME/mockyard-status.json` holds every seed's jobs or
  error).
* **Multibranch** with the plain Git branch source works against the GHES emulator
  (`multibranchPipelineJob { branchSources { git { remote(...) } } }`): a scan (`POST
  /job/<name>/build`) creates one job per branch with a Jenkinsfile, `BRANCH_NAME` set.
  Pull-request discovery needs `github-branch-source` and PR refs (`refs/pull/N/head`) in the
  emulator, which it does not have yet; nothing here is in the way of adding them.

## Security

Unsecured by default (no authentication; anonymous can do everything; CSRF protection stays
on). Two ways to secure it:

* **`jenkins.security` in the topology**: Jenkins's own user database with the listed users
  (password from the topology, else generated per environment) and an API token each, and an
  authorization strategy Mockyard sets: with `matrix-auth` in the plugin set a project matrix
  (`admin: true` -> Overall/Administer, `permissions: [Group/Name, ...]` as listed,
  `anonymous_read` -> Overall/Read for anonymous), without it "logged-in users can do
  anything" (`permissions` then refused). This wins over the project's CasC.
* **The project's CasC** (`securityRealm`, `authorizationStrategy`): applied as written.
  Mockyard adds its own user to Jenkins's user database and, for a matrix strategy, grants it
  Overall/Administer. A CasC strategy without a realm gets Jenkins's own user database (a
  warning in `status`: nobody could log in otherwise). Another realm (LDAP, SAML) or strategy
  (role-based): Mockyard cannot add its user, says so in `status`, and the facade cannot work.

Mockyard's own admin user is `mockyard`, with a fixed API token generated per environment
(`.mockyard/<env>/jenkins-auth.json`, mode 0600, with the users' passwords and tokens). The
facade, the health checks (inside the pod, the token never on a command line) and `wire`
authenticate as it; unsecured, the header is ignored. Tests read users with
`yard.jenkins.user("alice")` (`password`, `token`) and act as one with
`yard.jenkins.as_user("alice")`; `hub_setup` gets `${jenkins.users.<name>.token}` and
`.password` for an application under test that calls Jenkins.

**Crumbs** (verified live): a request authenticated with an **API token** needs no crumb; a
**password** (or session) request does: without one Jenkins answers 403 `No valid crumb was
included in the request`. `JenkinsClient` always fetches one (bound to its session cookie) and
retries once with a fresh one on that 403. Anonymous requests to a secured Jenkins get 403 (or
a 302 to `/login` for pages). The probes use `/whoAmI/api/json`, which answers whatever the
security.

Not covered: groups (Jenkins's own database has none, so `input submitter 'release-managers'`
matches a *user* of that name only), LDAP/SAML/OIDC realms, folder-level credentials stores.

## Agents

Production Jenkins builds on agents, not on the controller. `jenkins.agents` gives the hub
**static inbound agents**: each entry is `replicas` pods of an image you choose, each pod a
permanent Jenkins node with the entry's labels, connected over WebSocket.

```yaml
images:
  - {ref: localhost/acme/ci-agent:dev, local: true}   # podman build -t localhost/acme/ci-agent:dev .
  - docker.io/library/python:3.12-slim-bookworm       # pinned, like every image
jenkins:
  executors: 0                     # the default once agents are declared (production shape)
  agents:
    - name: linux
      labels: [linux, docker]
      image: localhost/acme/ci-agent:dev   # any image with the project's toolchain
      executors: 2
      replicas: 1                  # >1: nodes linux-1 .. linux-n with the same labels
      env: {PIP_INDEX_URL: "${mocks.pypi.url}"}
      resources: {limits: {memory: 2Gi}}
    - name: fallback
      labels: [jenkins-slave, pipelib-fallback]
      image: docker.io/library/python:3.12-slim-bookworm
      mode: exclusive              # only builds that ask for its labels
      executors: 1
```

Keys (docs/topology.md, "Jenkins"): `name` (a DNS label; the node is `<name>`, or
`<name>-1..n` with several replicas), `labels`, `image`, `executors` (default 2), `replicas`
(default 1, 0 allowed: a declared agent tests can scale up), `mode` (`normal` or `exclusive`),
`env` (values may use the `hub_setup` variables; the agent also gets the `MOCKYARD_*` URLs of
the emulators and mocks), `resources` (`requests`/`limits` of `cpu`/`memory`; default requests
50m and 256Mi, limit 1Gi).

**The built-in node** keeps `jenkins.executors` and `jenkins.labels`. Without `agents` nothing
changes (2 executors, everything builds there). With `agents`, `executors` defaults to **0**:
`agent any` lands on an agent, as in production; set it explicitly to build on the controller
too. `jenkins.labels` still labels the built-in node (useful only with executors > 0).

**Images.** The agent image goes through the registry proxy like every image: declare it under
`images:`, as a local image (built with `podman build`, served from the store without a load
step) or pinned (fetched, locked, bundled, works offline). The topology check refuses an agent
image that is not declared for the hub: `jenkins.agents[0].image: ... is not declared under
images: for the hub; add {ref: ..., local: true} ...`.

### How the agent runtime gets into any image

Nothing Jenkins-specific is needed in the image. Each pod has:

* an **init container from the Jenkins image itself** (already pinned, built and served to the
  hub: nothing new is downloaded, so it works offline and from bundles). It copies the
  image's Java 17 runtime (`/opt/java/openjdk`, 87 MB) and the remoting jar out of
  `jenkins.war` (`WEB-INF/lib/remoting-3261.v9c670a_4748a_9.jar`, the very file the controller
  serves as `/jnlpJars/agent.jar`, so agent and controller versions always match) into an
  emptyDir, and writes the launcher;
* **your container**, running `sh /mockyard-agent/launch.sh` with your image's own `sh`, user
  and environment: it records which tools it finds, picks a Java (the injected one; your
  image's own Java 17+ when the injected glibc build cannot run), and runs
  `agent.jar -webSocket -noReconnect` in a loop (a disconnected agent restarts in 3 s;
  remoting's own in-process reconnect restarts the JVM through `UnixSlaveRestarter`, which hung
  in a container when tried);
* the workspace `/home/jenkins/agent` on an emptyDir per pod, the node's inbound secret mounted
  from the Secret `mockyard-jenkins/jenkins-agents`.

**WebSocket** was chosen because it needs no configuration: no TCP agent port to open or
publish, it goes through the Service's HTTP port, and it works with security on (the inbound
secret authenticates the agent; no user identity is involved). The secret is an HMAC of the
node name under the controller's key, which lives in its emptyDir `JENKINS_HOME`: after
Jenkins starts, `up` reads every node's secret through the script console (as Mockyard's admin
user) and writes the Secret; each Deployment's template carries a hash of its secret, so a new
controller pod rolls the agents with the new secrets.

**Minimum image:** a POSIX `sh` (busybox's is fine), glibc (for the injected Java), and the
tools your builds call. Any user works (tested: uid 1001 without a passwd entry); the
workspace and the runtime folder are world-writable emptyDirs.

| Image | Result |
|---|---|
| `python:3.12-slim-bookworm` (Debian, glibc), as root | works |
| the same plus `make`, `USER 1001` (no passwd entry) | works: `sh` steps run as uid 1001 |
| `python:3.12-alpine` (musl) | **does not start**: the injected Java fails (`Error relocating ... symbol not found`); `up` (or `scale`) fails naming the agent: `... cannot start: the Java runtime Mockyard injects (a glibc build) does not run in this image ..., and the image has no Java 17+ of its own. Use a glibc-based image ... or install Java 17+ in it (Alpine: apk add openjdk17-jre-headless)`. With `openjdk17-jre-headless` installed the launcher uses that Java (not verified live) |
| an image without `sh` (distroless, scratch) | cannot work: the launcher and every `sh` step need a shell |

**git.** `checkout scm` (and the git plugin's steps) run `git` on the agent. Mockyard does not
inject one (a dynamically linked git with its libraries and helpers is not cheap to carry
into an arbitrary image); the launcher reports a missing `git` at start: `up` logs a warning
and `status` says `no git: checkout scm fails` for that node. Install git in the image when
the Jenkinsfile checks out (a Pipeline script from SCM reads the Jenkinsfile on the
controller, so the build starts, but its `checkout scm` fails).

### Nodes and Configuration as Code

Mockyard's settings script (after CasC, at every start, reset and `wire`) **re-asserts the
agents' nodes**: it creates missing ones, replaces changed ones, removes Mockyard nodes no
longer wanted (a scaled-up extra, an agent dropped from the topology) and brings them back
online. It recognises its nodes by their description (`Mockyard agent: <name> ...`).

**A project CasC that declares its own `nodes:`** (pipelib's and relcut's real files do: an
inbound permanent node `pipelib-fallback-1` and an ssh node `relcut-agent-1`): JCasC's
`jenkins.nodes` replaces Jenkins's whole node list. So that applying it (at every reset)
does not delete Mockyard's nodes and disconnect their agents, a project with `casc/` gets a
second CasC file from Mockyard, `$JENKINS_HOME/init.groovy.d/mockyard-agents.yaml` (in
`CASC_JENKINS_CONFIG` after the project's folder), listing Mockyard's nodes exactly as the
settings script creates them; JCasC concatenates the `nodes:` lists of its files. (Without it,
a reset deleted and re-created the nodes, and once an agent did not get back in for 300 s.)
The rule:

* the project's nodes are kept **as declared** and stay offline: no pod is behind them (an
  ssh launcher needs `ssh-slaves` as a project plugin, or CasC fails to load). `status` lists
  them: `project node(s) from Configuration as Code without a pod: pipelib-fallback-1,
  relcut-agent-1 (offline, offline)` (a warning). A build asking for a label only such a node
  carries waits (`JenkinsBuildStuck`, "every node that has it is offline");
* Mockyard's agents stay connected through CasC; should a node still be re-created (a project
  file that removes nodes some other way), the reset waits until its agent is back;
* a topology agent with the **same name** as a CasC node replaces it (Mockyard's definition
  wins; `up` logs it): the way to put a pod behind a node the project declares.

### Levers: `yard.jenkins.agent(name)`

`yard.jenkins.agents()` lists the topology's agents; `agent(name)` takes an agent name (all its
nodes) or a node name (that node). Every lever that changes something returns an
`AgentChange`: `restore()` undoes it, so does leaving a `with` block, and **every
`yard.reset()` and the end of the session restore the topology's agents** (all nodes online,
every pod running, the topology's replica counts).

| Lever | What happens | What a build observes (measured, Jenkins 2.479.1) |
|---|---|---|
| `offline(reason)` / `online()` | Jenkins-side "Mark temporarily offline"; the agent stays connected | a running build carries on; new `node(label)` work waits in the queue (`‘linux’ is offline`, or `All nodes of label ‘x’ are offline`); `run()` raises `JenkinsBuildStuck` ("every node that has it is offline") when it times out |
| `disconnect(reason)` | the controller closes the channel; the agent process restarts and reconnects | node back online in about 4 s; a running `sh` step prints `linux seems to be removed or offline ...; will wait for 5 min 0 sec for it to come back online`, then `linux is back online`, and **the step and the build carry on** (the process kept running on the agent): SUCCESS |
| `kill()` | deletes the pod (its processes die at once, the workspace is gone); the Deployment starts a new pod under the same node name | Jenkins sees the node offline after 2 s (`Connection was broken`); the new pod is online after 5 s; the running `sh` step then fails: `ERROR: missing workspace /home/jenkins/agent/workspace/<job> on linux`, result **FAILURE** about 6 s after the kill; `post` runs, a `node('jenkins-slave')` there runs on the other agent |
| `kill(hold=True)` | the same, but the Deployment is scaled to 0: the node stays offline | the `sh` step waits **5 minutes**, then `linux has been removed or offline for 5 min 0 sec; assuming it is not coming back, and terminating shell step`, `Timeout waiting for agent to come back`, result **ABORTED** (313 s after the kill); `post` runs (`currentBuild.currentResult` is `ABORTED`), and a `node('jenkins-slave')` in it runs on the fallback agent |
| `scale(n)` | that many nodes and pods; 0 removes the agent's nodes | with 0 and no other node carrying the label, a `node(label)` waits with `There are no nodes with the label ‘linux’` (`JenkinsBuildStuck`: "no node has it"); removing a node under a running build ends its step like a held kill |
| `wait_online()`, `wait_offline()`, `states()`, `is_online` | | `states()` is node -> `NodeState` (`online`, `temporarily_offline`, `offline_reason`, `idle`, `labels`) |

`kill` and `scale` need the hub's kubectl (the in-process cluster backend); `offline`,
`online` and `disconnect` go through the script console only. A failing `scale` (an image that
cannot start) raises with the agent's last log lines; the next reset restores.

```python
def test_report_from_the_fallback_agent(yard):
    jk = yard.jenkins
    build = jk.start("orders-api-main")
    build.wait_for_input()                         # or: wait until the console shows a step
    jk.agent("linux").kill()                       # the agent dies mid-build
    done = build.wait(expected_result="FAILURE")
    assert "REPORTED from fallback" in done.console  # post { always { node('jenkins-slave') {...} } }
```

### Status, `up`, cost

* `up` waits until every agent is connected (span `agents` in the timings). It fails at once
  when a pod cannot pull its image (`ImagePullBackOff`: the hint names `images:`), its init
  container fails or its launcher exits (no usable Java), and otherwise after 300 s, naming
  the agent, its node and image and the last log lines of the failing container.
* `status` adds `jenkins disk`, Jenkins' own node monitors (Free Disk Space and Free Temp
  Space, refreshed about hourly): a **fail** when Jenkins took a node offline for lack of
  space (by default at 1 GiB free; Mockyard leaves the thresholds alone, a project's CasC may
  set them), a **warning** below the warning threshold (default 2 GiB). A build waiting for
  such a node raises `JenkinsBuildStuck` naming the disk.
* `status` adds `jenkins agents`: every node with its state, labels, executors, mode, image,
  the Java in use and the tools found (`git bash curl python3 make mvn node npm docker java`
  are looked for); a **fail** when a node is missing or not connected, a **warning** when one
  is marked offline, lacks git, or the project's CasC declares nodes without pods.
* `doctor` budgets 512 MiB per agent pod (`replicas` summed over the agents).
* **Measured** (Podman VM, modern profile, `tests/live/test_live_jenkins_agents.py`): an agent
  pod uses 105 to 140 MiB idle (the remoting JVM at `-Xmx256m -XX:+UseSerialGC
  -XX:TieredStopAtLevel=1`, cgroup `memory.current`), 125 to 165 MiB after a small build; 87
  MB of disk for the copied Java plus the workspace. A pod is connected about 5 s after it is
  created (init container copy and `jar` extraction about 1-2 s, then the JVM); `up` of the
  whole environment with three agents was 64 to 69 s on a warm cache; `scale(1 -> 2)` 2.5 s,
  `scale(0)` 0.4 s; a reset that restores killed, held, scaled and offline agents 3 to 5 s, a
  reset with nothing to restore 0.3 s (also with the project CasC's `nodes:`); a `label`
  build on an agent 1.7 s.

## How it is deployed

| What | How |
|---|---|
| Image | `localhost/mockyard/jenkins:2.479.1-<hash>` (about 345 MiB compressed), built by the fetch recipe `jenkins` (docs/fetch.md) for the node's platform: stock `jenkins/jenkins:2.479.1-lts-jdk17` (pinned digest) plus one layer with the effective closure's `jenkins-plugin` files in `/usr/share/jenkins/ref/plugins`. No container build. |
| Loading | Built into the fetch cache under its tag; the registry proxy serves it to the hub's node only, which pulls it when the Jenkins pod first starts (the rollout wait allows 600 s). |
| Workload | Deployment `mockyard-jenkins/jenkins` (Recreate, one replica), `JENKINS_HOME` on an emptyDir: every pod start is a fresh Jenkins, configured from code. Memory request 1 GiB, limit 2 GiB. |
| JVM | `-Djenkins.install.runSetupWizard=false -Dhudson.model.UpdateCenter.never=true -Dhudson.model.DownloadService$Downloadable.defaultInterval=<max>` (no update-center or tool metadata downloads), `-Dsun.net.inetaddr.ttl=10 -Dsun.net.inetaddr.negative.ttl=0`, `-Xss512k -Xms256m -Xmx768m`. |
| Project folder | hostPath `share/jenkins` at `/mockyard/jenkins` (read-only): `casc/`, `jobs/`, `secrets/`. |
| Init | `init.groovy.d/mockyard.groovy` (ConfigMap `jenkins-init`), after CasC on every start and after every reset: Mockyard's settings, security and its admin user, the seeds; status in `$JENKINS_HOME/mockyard-status.json`. Secret `jenkins-mockyard` (`/run/mockyard`): the admin token and the `jenkins.security` users. A change to either rolls the pod. |
| Names | Service `mockyard-jenkins/jenkins` on port 80 and 8080; CoreDNS aliases `jenkins` and every `hostnames` entry in the hub. The namespace is not called `jenkins`: a namespace of that name would make the bare name `jenkins` answer NODATA in other namespaces. |
| DNS before start | An init container waits until every emulator hostname (GHES and its enterprise hostname, every mock hostname) resolves three times in a row: a JVM caches failed lookups. |
| Readiness | Startup and readiness probes on `GET /whoAmI/api/json` (503 while Jenkins is loading, answered whatever the security). `up` then waits until every plugin of the effective set is installed and active, the labels are there and the seeds ran. |

`mockyard status` adds three checks: `jenkins` (answers, executors, URL, labels),
`jenkins plugins` (`89 plugin(s) active, 0 failed (89 pinned, 2 added by the project:
generic-webhook-trigger, matrix-auth)`; an **error** when a plugin of the effective set
failed to load, is missing, or lacks a required dependency) and, with a Jenkins folder or
security, `jenkins config` (`Configuration as Code applied, 1/1 Job DSL seed(s) ok (4
job(s)), security: matrix`, warnings, and an error for a failed seed). When Jenkins does not
answer because CasC failed, `jenkins` says so with the JCasC message. When security is on,
the checks run inside the pod as Mockyard's admin user.

From the host, the yard cluster backend opens a second supervised port-forward to
`deployment/jenkins` (local port 8080 when free). By hand:
`mockyard kubectl hub -- -n mockyard-jenkins port-forward deploy/jenkins 8080` and open
`http://127.0.0.1:8080/` (log in as `mockyard` with the token from
`.mockyard/<env>/jenkins-auth.json` when secured).

What the set means for Jenkinsfiles:

* Declarative (`pipeline { agent any ... }`) and scripted pipelines both work, including a
  library entrypoint that is a declarative pipeline with a `node` call inside `post`.
  Declarative validates `node` strictly: a bare `node { ... }` fails to compile with
  `Missing required parameter: "label"`; give a label: `node('') { ... }` means any node.
* Steps include `lock` (options and step), `input`, `httpRequest`,
  `readJSON`/`writeJSON`/`readYaml`/`findFiles`/`zip`, `junit`, `timestamps()`/`ansiColor()`,
  `cleanWs`, `withCredentials` (username/password, string, file, SSH key), `build`,
  `nodejs`/`tool` (tool installations still need configuring, e.g. in CasC), `docker.*` (no
  Docker daemon: see Limits), plus the basic steps.
* Without agents, builds run on the built-in node; `executors` bounds concurrency, and a
  `node { }` inside `post` needs a second free executor (default 2). With `jenkins.agents`
  they run on the agents ("Agents").

**Node labels.** Without agents the built-in node is the only node, so a `node('<label>')`
step or an `agent { label '<label>' }` waits forever for a label it does not have.
`jenkins.labels` gives it labels (added to whatever CasC sets); `jenkins.agents` adds nodes
with theirs. `status` fails when a configured one is missing. A build stuck on a label no node
has is reported as `JenkinsBuildStuck` by `run()` and `wait_for_build()` when they time out,
naming the label and these settings (read from the queue: a waiting `node` step is a queue
item `part of <job> #<n>` whose reason says "‘Jenkins’ doesn’t have label ‘x’" or "There are
no nodes with the label ‘x’"); a label whose nodes are all offline ("All nodes of label ‘x’
are offline", "‘x’ is offline") is reported the same way, naming the agent levers.

**Guard against silent no-ops.** A step or syntax whose plugin is missing must never pass
unnoticed: the status/`up` plugin check fails on plugins that did not load or lack
dependencies, and the facade's `run()` and `wait_for_build()` inspect the console
(`mockyard.jenkins.diagnose`): a `No such DSL method`, `Invalid option type`, `No signature of
method: WorkflowScript.x()` error, or a SUCCESS build that ran no step at all, raises
`JenkinsBuildSuspicious` (even when the result is the expected one) or adds the hint to
`JenkinsBuildFailed`, naming the plugin that usually provides the step. Pass
`check_console=False` to accept such a build.

### HTTPS and the environment CA

The controller and the agents trust the environment CA (docs/tls.md), so a Jenkinsfile calls
`https://<mock or GHES hostname>` without any setup. Without emulators there is no CA and
nothing changes.

| Call | Trusts the CA through |
|---|---|
| `httpRequest`, Groovy `new URL(...)`, plugins (the controller's and the agent's JVM) | `-Djavax.net.ssl.trustStore`: the JDK's `cacerts` plus the CA, written by an init container |
| `sh` steps and `checkout`: curl, git, Python, Node | `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS` |
| Java that a build step starts (Maven, Gradle) | **not set up**: it uses the image's own JDK. Give the agent `env: {JAVA_TOOL_OPTIONS: "-Djavax.net.ssl.trustStore=/mockyard-agent/java/lib/security/cacerts"}` (Java then prints `Picked up JAVA_TOOL_OPTIONS` on stderr) |

On an agent the variables name `/mockyard-agent/ca-bundle.pem`: the image's own CA list (its
system bundle and whatever file these variables already name) plus `ca-bundle.pem`, so a
corporate CA baked into the image keeps working. On the controller they name the mounted
`ca-bundle.pem`; a variable set in `jenkins.env` wins. A step that sets one of them itself, or
runs a tool with its own trust store, is on its own. Another CA (`tls.ca` edited) rolls Jenkins
and its agents on the next `up` or `wire`.

## Webhooks into Jenkins

The GHES emulator delivers App webhooks (docs/ghes.md) to any in-cluster URL, Jenkins's
included. Which endpoint receives them depends on the plugins the project adds:

| Endpoint | Plugin | Status |
|---|---|---|
| `/generic-webhook-trigger/invoke?token=<t>` | `generic-webhook-trigger` (project addition) | works end to end (live test): an App `push` webhook builds the job whose `genericTrigger` has that token, with the payload's variables (`$.ref`, `$.repository.full_name`); anonymous access is fine (the token selects the job). The same with an **organization webhook** (`yard.github.create_hook("acme", url=..., events=["push"])`, no App: how a Jenkins without GitHub plugins is triggered): live test `test_org_webhook_push_builds_through_generic_webhook_trigger` |
| `/github-webhook/` | `github` (project addition) | would receive `push`; not verified (needs the GitHub plugin's server configuration in CasC) |
| `/git/notifyCommit?url=<clone url>` | `git` (default) | answers 401 without the git plugin's access token (`?token=`, set in CasC / Manage Jenkins); not set up by Mockyard |

A filter on PR labels can match: GHES `pull_request` payloads carry the PR's `labels`, and
adding a label raises `pull_request` `labeled` with `label` (docs/ghes.md, "Labels"); not
verified against a Jenkins job here.

## The client: `mockyard.jenkins`

`JenkinsClient(base_url, timeout=30, transport=None, auth=None)`, httpx-based and typed:

| Area | Methods |
|---|---|
| Health | `info()`, `version()`, `plugins()`, `failed_plugins()`, `whoami()` |
| Jobs | `jobs(recursive=True)` -> `JobSummary(name, full_name, url, cls, kind)`, `job(name)`, `exists`, `create_job(name, xml, update=True)`, `update_job`, `delete_job`, `config_xml`, `inspect(name)` -> `JobConfig`, `create_branch_job(name, BranchJob)` |
| Builds | `trigger(job, parameters=None)` -> queue id (booleans sent as `true`/`false`), `wait_queue(id)` -> build number, `build(job, n)` -> `BuildInfo`, `wait_build`, `build_numbers`, `builds_since(job, ms)`, `latest_build_number`, `console`, `artifact(job, n, path)`, `test_report`, `stop_build`, `cancel_queue_item`, `queue()` |
| Input | `pending_inputs(job, n)` -> `PendingInput(id, message, proceed_text, parameters)`, `proceed_input(job, n, input_id=None, parameters=None)`, `abort_input(job, n, input_id=None)` |
| Stages | `stages(job, n)` -> `Stage(name, status, duration_ms, start_ms, tag, error, skipped)` (`wfapi/describe` plus declarative's `STAGE_STATUS` tags), `restart_from_stage(job, n, stage)` -> queue id |
| Libraries | `configure_library(...)` -> `Library`, `libraries()`, `remove_library`, `remove_all_libraries` |
| Credentials | `create_username_password`, `create_secret_text`, `create_secret_file`, `create_ssh_key` (global, system store; create or update), `credentials()`, `remove_credentials(ids or None)` |
| Settings | `set_executors(n)`, `set_global_env({name: value or None})`, `reapply()` (CasC, Mockyard's settings, seeds again) |
| Baseline | `baseline()`: cancel the queue, abort running builds, delete every top-level item, remove every global library, system credential and global env var, without a restart |
| Scripts | `script(groovy, check=True)` (raises `ScriptError` on a Groovy/Java stack trace: the script console answers 200 either way), `run_script(text)` for `mockyard.jenkins.scripts` scripts |

Job builders and readers (`mockyard.jenkins.jobs`): `BranchJob(repository_url, branch,
script_path="Jenkinsfile", credentials_id=None, parameters={}, lightweight=True).to_xml()` is a
Pipeline job, "Pipeline script from SCM" with the Git SCM on one URL and branch spec
`*/<branch>`. **Parameters are typed**: a `str` default is a string parameter, `bool` a
boolean, a list a choice (the first is the default), `Param.password(...)`,
`Param.text(...)`, `Param.string(...)` explicitly. `inline_pipeline_xml(script)`;
`parse_job_config(xml)` -> `JobConfig(kind, definition, repository_urls, branches,
branch_specs, script_path, credentials_ids, parameters, parameter_types, lightweight,
disabled)`, which also reads freestyle and multibranch configs.

Details that matter: nested job names are quoted per segment (`team/my job` ->
`/job/team/job/my%20job`); the CSRF crumb is fetched once and refreshed once when Jenkins
rejects it. Libraries, credentials, settings and restarts go through the script console: each
script receives its arguments as base64-encoded JSON (never interpolated into Groovy) and
prints one `MOCKYARD-RESULT <json>` line; anything else raises `ScriptError`.

## The facade: `yard.jenkins`

Cluster backend only; elsewhere `yard.jenkins` raises `JenkinsUnavailable` (a
`NotYetAvailable`) naming what is missing. It authenticates as Mockyard's admin user.

```python
def test_release(yard):
    jk = yard.jenkins
    build = jk.start("project/release", {"DRY_RUN": False, "BUMP": "minor"})   # a seeded job
    build.wait_for_input()                                  # the input step is waiting
    jk.as_user("alice").proceed_input(build.job, build.number, "Deploy", {"TICKET": "CHG-1"})
    done = build.wait()                                     # asserts SUCCESS
    assert [s.status for s in done.stages()] == ["SUCCESS"] * 4
    assert "Lock acquired on" in done.console
```

| Method | What |
|---|---|
| `run(job, parameters=None, timeout=300, expected_result="SUCCESS", check_console=True)` | trigger, wait, report; a different result raises `JenkinsBuildFailed` (an `AssertionError`) with the failed stage (`.stage`, also in the message), the error lines and the console tail; `expected_result=None` checks nothing; `JenkinsBuildSuspicious` and `JenkinsBuildStuck` as above |
| `start(job, parameters=None)` -> `JenkinsBuild` | trigger and return once it has a number, without waiting (to answer its input, stop it, watch it) |
| `wait_for_build(job, after=None, timeout=300, expected_result="SUCCESS")` | the first build numbered above `after` (builds started by someone else: the application under test, a webhook); with `after=None` the latest |
| `latest_build_number(job)`, `build(job, n)`, `build_for(job, n)` | baseline for `after=`; an existing build (waited for); a handle without waiting |
| `create_branch_job(repo, branch, name=None, script_path="Jenkinsfile", parameters=None, credentials_id=None, lightweight=True)` | returns the job name (default `<repo name>-<branch>`); typed `parameters`; `repo` is `owner/name` (the GHES emulator's clone URL) or a URL |
| `create_job(name, xml)`, `delete_job(name)`, `list_jobs()`, `jobs()`, `wait_for_job(name)`, `inspect_job(name)`, `assert_job(...)` | jobs |
| `configure_library(...)`, `list_libraries()`, `remove_library(name)` | global shared libraries |
| `create_credential(id, username, password)`, `create_secret_text(id, secret)`, `create_secret_file(id, file_name, content)`, `create_ssh_key(id, username, private_key, passphrase=None)`, `delete_credential(id)`, `credentials()` | global credentials (removed at the end of the test) |
| `set_env(**values)` | global environment variables (`None` removes one; cleared at the end of the test and by every reset) |
| `set_executors(n)` | executors of the built-in node; with 0 a Pipeline build still starts (on a flyweight executor) but its `node` / `agent` waits in the queue as `part of <job> #<n>` (verified live; a freestyle build waits itself); the topology's value comes back on reset |
| `reapply()` | CasC, Mockyard's settings and the seeds again |
| `user(name)`, `as_user(name, token=True)`, `anonymous()` | `jenkins.security` users: password and token; a `JenkinsClient` as that user (token, or password with crumbs); one without credentials |
| `observe()` | every build started since the test began that nothing waited for: added to `builds` and reported (also run at the end of every test and before failure artifacts) |
| `client`, `url` | the `JenkinsClient`, the port-forward URL |

`JenkinsBuild`: `job`, `number`, `result`, `parameters`, `duration`, `revisions`, `console`,
`console_tail()`, `artifacts()`, `artifact(path)`, `test_report()`, `refresh()`, `info`, and
for a running or finished build `pending_inputs()`, `wait_for_input(input_id=None,
timeout=120)`, `proceed(parameters=None, input_id=None)`, `abort_input(input_id=None)`,
`stop()`, `wait(timeout=300, expected_result="SUCCESS")`, `stages()`, `stage(name)`,
`failed_stage`, `restart_from(stage)` (declarative "Restart from Stage": a new build whose
earlier stages are `SKIPPED_FOR_RESTART`, stashes and environment kept).

Lifecycle: jobs, libraries, credentials and env vars created through the facade are removed
when the test ends; every reset (before each test, and `yard.reset()`) first brings Jenkins
back to its baseline (no jobs, libraries, credentials or global env vars; queue cancelled,
running builds aborted), then re-applies the project's configuration (CasC, Mockyard's
settings including the executors, the seeds), without a restart. When a test fails, the
console of every build it started, observed or that started during it is saved under
`artifacts/mockyard/<test id>/jenkins/<job>/<n>.log` with the other failure artifacts.

## In the state folder

Builds are reported to control (source `jenkins`, events `jenkins.build.completed` and
`jenkins.job.updated`), so Jenkins activity is in the same journal, timeline and files as GHES
and the mocks:

```
state/jenkins/jobs/<job>.yaml             kind, repository, branch, script_path, parameters, last_build
state/jenkins/jobs/<job>/builds/<n>.yaml  result, duration_ms, parameters, causes, revisions,
                                          remote_urls, artifacts, console_tail (last 40 lines)
```

A build is reported when the facade waits for it (`run`, `wait`, `wait_for_build`, `build`)
and, for every other build that started during the test (`client.trigger`, a webhook, the
application under test), at the end of the test (`observe`). Jenkins is not polled while the
test runs, and nothing is reported for a test that never touches `yard.jenkins`. Nested job
names keep their slashes (`state/jenkins/jobs/project/release/builds/1.yaml`).

## Limits

* **Toolchains** come from agents (`jenkins.agents`, "Agents"); the built-in node has Java 17,
  git and curl only. **No container daemon** anywhere: `agent { docker ... }`,
  `docker.image(...).inside`, `docker.build`/`push` fail on the agents too; stub image steps.
  **No dynamic agents**: no Kubernetes-plugin pod templates (`agent { kubernetes ... }`) or
  clouds; agents are static and scaled by tests. Permanent agents a CasC file declares
  (`nodes:`) are created but stay offline (no pod); with an `ssh` launcher the file needs
  `ssh-slaves` as a project plugin. Alpine (musl) agent images need their own Java 17+.
* **No PR builds**: the GHES emulator has no `refs/pull/N/head` refs, forks or labels; PR
  discovery (`github-branch-source`) would load as a project plugin but has nothing to
  discover.
* `tool`/`nodejs`/`jdk` steps need tool installations, which the project configures in CasC;
  the image's own Java 17 is on PATH, Node.js is not.
* Credentials: global system store only (no folder stores through the facade; CasC can
  declare them). The GHES emulator accepts any credentials, so a private repository also
  clones without one (check the identity in the `ghes.git.request` events).
* Security: Jenkins's own user database only; no groups, no LDAP/SAML.
* Jenkins 2.479.1 and these plugin versions may have published security advisories; they are
  kept for fidelity with production. Keep the instance inside the test cluster.
