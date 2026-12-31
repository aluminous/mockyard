# Spinnaker emulator (`mockyard.spinnaker`)

A Gate-shaped API that stores v2 pipeline templates and pipelines, runs a declared subset of
stages with real side effects (HTTP webhooks, `kubectl apply` to target clusters) and emits
Echo-shaped REST events. Behaviour follows a recording of real Spinnaker 1.25.4
(`fixtures/spinnaker/1.25.4/`, write-up `docs/poc-findings/golden.md`); every behaviour has a
row in `docs/FIDELITY.md`. Expressions are evaluated by `mockyard.spinnaker.spel`
(`docs/spinnaker-expressions.md`), called only from `expressions.py`.

Code: `model.py` (Orca shapes, ULIDs, Java HashMap order), `store.py` (state + entities),
`gate.py` (Gate API, admin API), `templates.py` (v2 planning), `executor.py` (DAG),
`stages/` (`webhook`, `deployManifest`, `evaluateVariables`, `wait`, `checkPreconditions` in
`preconditions.py`, `manualJudgment` in `judgment.py`, `patchManifest`/`deleteManifest`/
`findArtifactsFromResource` in `manifest_ops.py`, `pipeline` in `pipeline.py`,
`bakeManifest` in `bake.py`, `runJob`/`runJobManifest` in `run_job.py`), `patching.py` (patch
semantics of the recording deployer), `manifests.py` (Clouddriver's manifest handling and
artifact replacement), `artifacts.py` (fetchers, expected-artifact binding), `triggers.py`
(declared triggers, webhook matching), `deployer.py`, `echo.py`, `compat.py`,
`plugins.py`, `timing.py`, `config.py`, `app.py` (the emulator), `component.py`, `cli.py`.

## Running it

| How | Command |
|---|---|
| In the hub / `serve all` | `mockyard serve spinnaker --config <dir> --control <url>` (port 7303, HTTPS on 7403 with the environment CA, docs/tls.md; no client certificates there: that is the x509 port below); started by `serve all` when `config/spinnaker/` exists |
| Standalone | `mockyard spinnaker serve [--config config] [--port 8084] [--scale 0.1] [--data .mockyard/spinnaker-data]`: `serve all` for this emulator alone (docs/serve.md): Gate at `/`, admin at `/__spinnaker`, journal at `/__admin`; HTTPS on `--port` + 100, its CA in `<data>/ca` |
| Check a template | `mockyard spinnaker check template.json [--json] [--config config]` (exit 0 supported, 1 not, 2 bad input) |
| Test certificates | `mockyard spinnaker x509 init\|issue ...` (see "Authentication and authorization") |
| In tests | `yard.spinnaker` (below) |

## What is emulated and what is refused

Emulated: applications, v2 templates (create/update/delete/tags/plan), templated and plain
pipeline configs, direct, v2 and webhook triggers, executions with Orca's status semantics (DAG,
`stageEnabled`, `failPipeline`, `continuePipeline`, `completeOtherBranchesThenFail`,
`failOnFailedExpressions`, cancel), `limitConcurrent`/`keepWaitingPipelines`, pipeline
`expectedArtifacts`, `stageTimeoutMs`, synthetic stages (below), the stage types below, Echo
REST events, skipping a wait through `PATCH /pipelines/{id}/stages/{stageId}`. Section
"Pipeline features" below has the details (golden capture 3, `docs/poc-findings/golden-capture-3.md`).

Refused by the compatibility report (trigger answers `501` naming them; templates/pipelines
are still stored, as Gate would): stage types without an implementation (never recorded:
`scaleManifest`, `undoRolloutManifest`, `jenkins`, ...); `runJob` with a cloud provider other
than kubernetes;
bakeManifest renderers other than KUSTOMIZE and inputs other than `git/repo`;
`clusterSize` preconditions (they need Clouddriver's cluster model); patchManifest merge
strategies other than strategic/merge/json, dynamic targets with criteria other than
`newest`/`second_newest`/`oldest` (`largest`/`smallest` need replica counts; no recording);
webhook
`waitForCompletion` and monitoring options; `deployManifest` with traffic management or a
stage-level `expectedArtifacts`; execution windows; template `exclude`; expressions outside the
evaluator's subset. Declared `triggers` and `notifications` are accepted (the report notes them). Problems confined to a stage with a
`stageEnabled` condition do not block the trigger (the stage fails only if it starts).
`strict: false` (spinnaker.yaml) runs everything anyway. A Python plugin (below) makes a stage
supported.

## Configuration (`config/spinnaker/`)

```yaml
# spinnaker.yaml
timing: {scale: 0.1}          # any Timing field (timing.py) plus the global scale
strict: true                  # refuse unsupported pipelines at trigger time
credentials_visible: false    # GET /credentials lists accounts (recorded: [])
bake:                         # bakeManifest (KUSTOMIZE)
  kustomize: /path/to/kustomize   # default $MOCKYARD_KUSTOMIZE, kustomize on PATH, kubectl kustomize
  git_cache: /var/cache/gitrepo   # git/repo clones (default: a temp dir)
```

Like every file here, a change of `bake.kustomize` or `bake.git_cache` takes effect with the
next reload (no restart).

Rosco 1.25.4 bundles kustomize **v3.8.5**; the emulator image carries v5.8.3. For the
recorded kustomizations (base, an overlay with `namespace`/`commonLabels`/`commonAnnotations`,
an overlay with `patchesStrategicMerge`) v5 renders byte-identical YAML (deprecation warnings
go to stderr and are dropped); error texts differ. Point `bake.kustomize` at a v3.8.5 binary
when byte-identical errors (or `bases`, generator suffix and ordering details of other
kustomizations) matter.

In a Mockyard environment `accounts.yaml` is **generated** from the topology's `spinnaker:`
section (docs/topology.md, "Spinnaker accounts"): one account per entry, with the accounts
kubeconfig Mockyard mounts at `/mockyard/spinnaker-kube/config` and context = account name.
Keep it out of your config folder there; write it yourself only for `serve`/standalone use.

**Artifact accounts** live in `config/spinnaker/artifacts.yaml` (same `artifacts:` section as
below; never generated, so it is the place in every mode, merged after `accounts.yaml`):

```yaml
# artifacts.yaml
artifacts:
  github: [{name: ghe-shipit, token: ghp_..., useContentAPI: true}]
  gitrepo: [{name: ghe-git, token: ghp_...}]
hosts:                          # artifact URL host -> where the emulator fetches it
  ghe.example.com: ghes         # `ghes`: this environment's GHES emulator
  files.example.com:8443: http://127.0.0.1:7602/files   # or a base URL (host:port first)
```

A token is needed for a private repository: the GHES emulator accepts any token, but without
one Clouddriver sends no credentials, so `github/file` gets `404` and a `git/repo` clone
`could not read Username` (the stage's message then adds `no token configured for artifact
account <name>`). Public repositories work without one.

When the environment has a GHES emulator (`config/ghes.yaml`), two accounts exist by default:
`ghes` (`github/file`, content API) and `ghes-git` (`git/repo`), both with the first configured
user token. An artifact's `reference` names the URL; the account only supplies credentials.

**Production hosts.** Pipelines under test name production URLs
(`https://ghe.example.com/platform/app.git`, `.../api/v3/repos/...`). `hosts` replaces the
scheme and host of every artifact URL the emulator fetches (`git/repo` clones, `github/file`
and `http/file` downloads) with the mapped base URL, keeping path and query. `ghes` is this
environment's GHES emulator: `PUT /__spinnaker/hosts {"ghes": url}`, else
`$MOCKYARD_GHES_URL`, else `http://127.0.0.1:7301` (GHES's default port, right for
`serve all` with the default port base and for the hub's emulator Pod; with another port base
write the URL). GHES's `enterprise.hostname` maps to `ghes` by default. At run time
`PUT /__spinnaker/hosts {host: target}` adds entries (null removes; `GET` lists them; a reset
keeps them): `yard.spinnaker` maps the GHES URL a test sees, so references built from
`yard.github.url` work in the emulator too (the cluster backend's forward
`http://127.0.0.1:<port>` goes to the Pod's GHES). An unmapped host that does not resolve
fails like Clouddriver (`java.net.UnknownHostException: <host>`) and names `hosts:`.

```yaml
# accounts.yaml
deployer: kubectl             # or recording; default kubectl when an account has a kubeconfig
accounts:
  - name: target-a
    kubeconfig: ../kube/config   # relative to this file
    context: target-a
    kinds: [namespace, service, configMap, secret, deployment, Rollout.argoproj.io]
                                 # optional; omitted = every kind allowed (deviation)
artifacts:
  http: [{name: no-auth-http-account}]       # default, with embedded-artifact
  github: [{name: ghes, token: ghp_..., useContentAPI: true}]
```

```yaml
# echo.yaml
order: emitted                # or shuffled (seeded jitter within timing.echo_shuffle_window)
seed: 0
endpoints:
  - {url: http://release-api.app:8080/spinnaker/events}   # POSTed to <url>/
  - {url: http://x/wrap, wrap: true}                       # {payload, eventName}
  - {url: http://x/flat, flatten: true, retryCount: 3, headers: {X-A: b}}
```

Seeds (restored on every reset): `applications.yaml` (`applications: [name | {name, email}]`),
`templates/*.json` (v2 templates), `pipelines/*.json` (configs with `application`, `name`).
Plugins: `plugins/*.py`. Every file is optional; unknown keys are errors. The whole directory
is one config section (`config-status/spinnaker`); a change re-applies everything, all or
nothing (a file that fails, a plugin too: `rejected`, the previous state stays).

### Timing

Defaults are real-time values from the recordings (reference run 31 s, webhook retry 10 s and
5-minute timeout, read timeout 20 s, artifact retries 100 s, Echo retries 200 ms apart, save
2.5 s and visibility 0.73 s). `scale` multiplies all of them.

All emulated delays go through one clock (`clock.py`). The default `RealClock` sleeps scaled
real time. Tests run the emulator on a `VirtualClock` (`SpinnakerEmulator(..., clock=,
io_timeout=)`): emulated time stands still while anything runs and jumps to the next wake-up
when the emulator is idle, so outcomes depend only on the order of emulated events, never on
machine speed. Real I/O freezes emulated time for up to `timing.io_timeout` real seconds; a
call still pending after that is a blocked call (other branches go on) and times out in
emulated time (a webhook after `webhook_read_timeout`). Tests synchronise on
`GET /__spinnaker/executions/{id}/wait?settled=1` (finished, siblings canceled, background
Clouddriver jobs done, final events emitted) instead of sleeping, and use
`VirtualClock.limit` to keep emulated time from passing a point while they act.

## Stage reference

| Type | Tasks | Notes |
|---|---|---|
| `webhook` | `createWebhook` | synchronous; 2xx ok, 4xx fail, 5xx/unknown host retried every 10 s up to 5 min, refused/dropped/timeout fail at once |
| `deployManifest` | resolveDeploySourceManifest, deployManifest, monitorDeploy, promoteOutputs, waitForManifestToStabilize, cleanupArtifacts, monitorCleanup, promoteOutputs, bindProducedArtifacts | sources `text` and `artifact` (`http/file`, `github/file`, `embedded/base64`); expressions in manifests; multi-document YAML and `List`; `namespaceOverride`; labels/annotations/moniker; ConfigMap/Secret versioning with reference rewriting; apply through the Deployer |
| `evaluateVariables` | `evaluateVariables` | outputs `key -> value` |
| `wait` | `wait` | until `waitTime` seconds (int or string, expressions allowed; missing = 0) after the stage start, checked about every second; `skipRemainingWait` (PATCH below) ends it about a second later; `skipWaitText` is display text |
| `checkPreconditions` | none on the stage; `checkPrecondition` on each synthetic child | preconditions `expression` and `stageStatus`; see below |
| `manualJudgment` | `waitForJudgment` | RUNNING until `PATCH /pipelines/{id}/stages/{stageId}` with `judgmentStatus` `continue` (SUCCEEDED) or `stop` (TERMINAL; STOPPED with `failPipeline: false`), `judgmentInput` for `#judgment(...)`; `notifications: []` added; the execution's state entity lists it under `waitingForJudgment` (stage, instructions, inputs, how to answer) |
| `patchManifest` | resolveTargetManifest, resolvePatchSourceManifest, patchManifest, monitorPatch, promoteOutputs, waitForManifestToStabilize, bindProducedArtifacts | `manifestName`+`location` (static) or `cluster`/`criteria` (dynamic); body from `patchBody` (map or list) or a `manifestArtifact`; `options.mergeStrategy` strategic/merge/json; `options.record` writes `kubernetes.io/change-cause` as Clouddriver's kubectl did (`kubectl patch <kind> <name> --kubeconfig=... --namespace=... --record=true --type=... --patch=...`), `false` keeps the previous one; `allArtifacts` = upstream artifacts; missing object / bad JSON-patch path -> `monitorPatch` TERMINAL with kubectl's text |
| `deleteManifest` | resolveTargetManifest, deleteManifest, monitorDelete, promoteOutputs | static, `label` (`kinds` + `labelSelectors.selectors[]`) and dynamic modes; `options.cascading` (`false`: orphan) and `gracePeriodSeconds`; deleting an absent object succeeds with an empty name list; deleted objects leave the ledger |
| `pipeline` | startPipeline, monitorPipeline (only with `waitForCompletion`) | starts the config named by `pipeline` (id) in `application` with trigger `type: pipeline`, `parentExecution`, `parentPipelineStageId`, `correlationId`, `parameters` = evaluated `pipelineParameters` (+ child defaults); context `executionId`, `executionName`, `status` (polled every 15 s); the child's stage outputs become the stage's outputs; child failure -> TERMINAL/STOPPED/FAILED_CONTINUE with `exception.source` naming the failed child stage, and (unless continuing) the child marked `canceled` by `parent pipeline`; canceling the parent (or a reset) cancels the child |
| `bakeManifest` | createBake, bindProducedArtifacts | `templateRenderer: KUSTOMIZE`, `inputArtifact` `git/repo` (cloned with git at `version` from any smart-HTTP server, e.g. the GHES emulator's `/<owner>/<repo>.git`; cached per repository and commit), `kustomize build` of the directory of `kustomizeFilePath`; produces an `embedded/base64` artifact named `outputName`, bound to the stage's `expectedArtifacts` (`resolvedExpectedArtifacts`) so a later deployManifest/patchManifest can name it by `manifestArtifactId`; kustomize failures -> Rosco's 500 `Bake failed: Error: ...`; a bake longer than `timing.bake_read_timeout` -> `NETWORK timeout` |
| `runJobManifest` (with `alias: runJob`, as Deck saves it), `runJob` | runJob, monitorDeploy, promoteOutputs, waitOnJobCompletion (+ bindProducedArtifacts, consumeArtifact) | Kubernetes only: one Job (`source` text or artifact, required/optional artifacts as deployManifest); `generateName` -> `kubectl create`, a named Job is deleted and applied again (`strategy.spinnaker.io/recreate`); waits polling every 10 s (120 minutes or `stageTimeoutMs`); Failed -> TERMINAL without exception; `propertyFile: <container>` (Deck's "capture output from logs", `consumeArtifactSource: propertyFile`) parses `SPINNAKER_PROPERTY_<KEY>=v` (key lower-cased) and `SPINNAKER_CONFIG_JSON=` lines into the context and `propertyFileContents`; the Job is never deleted (a reset deletes it: it is in the ledger). **Without `alias: runJob` the stage fails at start, as in real Orca** (`spinnaker check` says WILL FAIL). The recording deployer has no Job controller: a Job finishes at once, `RecordingDeployer(job_outcome=...)` decides how (default succeeded, empty log) |
| `findArtifactsFromResource` | resolveTargetManifest, findArtifactsFromResource, bindProducedArtifacts | outputs `manifest` (the live object, numbers as doubles) and `artifacts` (images, then ConfigMaps/Secrets from volumes, env and envFrom); dynamic mode adds `manifestName`; a missing object is retried for ~30 s, then Clouddriver's 404 |

**Synthetic stages.** A stage type can plan stages around itself (`StageType.before_stages`,
returning `SyntheticStage`s); the executor does the rest, as Orca does for any stage type:
children are created when the parent starts, from its evaluated context, inserted right
before it in the stage list with refId `<parent><n` (`<parent>>n` for after-stages),
`parentStageId`, `syntheticStageOwner` (`STAGE_BEFORE`) and `requisiteStageRefIds: []` (or
their siblings, for chained ones). They run like any stage (passes, Echo events with
`isSynthetic: true`, `#stage(name)` lookups, polling), in parallel, but never fail the execution
themselves: the parent completes after them with Orca's `determineStatus` (a TERMINAL child
gives the parent its own failure status, then STOPPED, CANCELED, FAILED_CONTINUE, all
SUCCEEDED). A failed child completes the parent at once; after the last successful one Orca's
`ContinueParentStage` check comes `timing.continue_parent` (0.1 s) later, and a check that found
siblings still running is re-queued `timing.continue_parent_retry` (5 s) later. Execution
status counts top-level stages only; a STOPPED stage with `completeOtherBranchesThenFail`
(synthetic ones included) still makes it TERMINAL at the end. The stored stage list is sorted
by refId (all recordings), children before their parent.

**checkPreconditions** (`stages/check-preconditions/`, 20 cases). The parent keeps
`preconditions` and has no tasks; each entry becomes a child `Check precondition (<type>)`
whose context is the parent's without `preconditions`, plus the precondition's keys (`type`
renamed `preconditionType`; its `failPipeline`, `continuePipeline`,
`completeOtherBranchesThenFail` decide the child's failure status) and
`type: checkPreconditions`.

* `expression`: the task evaluates `${<expression>}` (default `false`) and passes only if the
  result's text equals `true` ignoring case; the text is stored as a string in
  `context.context.expressionResult` (`{a=1}` for a map, `[true]` for a list). An expression
  written with `${}` was already evaluated when the stage started, so the stored expression is
  a JSON boolean. Undefined names, `null`, syntax errors and an empty expression fail with
  `expressionEvaluationSummary` and `exception.details.errors` (`Failed Expression
  Evaluation`); a plain false leaves no error text anywhere (`failureMessage` stays in the
  context). The compatibility report checks these expressions as `${<expression>}`.
* `stageStatus`: `context.stageName` must have `context.stageStatus`; otherwise the recorded
  `PreconditionFailureException` / `ConfigurationException`.
* `clusterSize`: refused (it needs Clouddriver's cluster and server-group model; both recorded
  outcomes depend on it).
* Statuses: default/`failPipeline: true` -> child and parent TERMINAL, execution TERMINAL,
  parallel branches CANCELED; `failPipeline: false` -> STOPPED, execution SUCCEEDED, downstream
  not run; `continuePipeline: true` (precondition or parent) -> FAILED_CONTINUE, downstream
  runs; `completeOtherBranchesThenFail` -> STOPPED, execution TERMINAL after the other branches;
  `stageEnabled` false -> parent SKIPPED, no children.

**Deployers.** `KubectlDeployer` (verified on a real cluster in M8,
`tests/live/test_live_reference_single.py`: multi-document apply and read-back,
ConfigMap versioning `-v000` reused when unchanged and `-v001` with the Deployment's references
rewritten when changed, `strategy.spinnaker.io/versioned: "false"`, `namespaceOverride`, the
missing-namespace failure identical to `failures/deploy-namespace-missing` with the image's
kubectl v1.31, deletion through the ledger on reset) runs `kubectl --kubeconfig K --context C apply -f - -o json`
per manifest (time-bounded), reads objects back, lists versions for ConfigMap/Secret
versioning, deletes on reset. `RecordingDeployer` keeps objects in memory and simulates the
recorded failures (missing namespace when `namespaces` is given, non-string ConfigMap data,
Deployment validation, custom `rules`). Stabilisation: with kubectl, Deployments,
StatefulSets and DaemonSets wait for `observedGeneration` and available replicas (assumed);
other kinds are stable after the recorded task time.

**Plugins** (`config/spinnaker/plugins/*.py`):

```python
from mockyard.spinnaker.plugins import override, stage

@stage("runJobManifest")
async def run_job(ctx):                 # ctx.context, ctx.parameters, ctx.execution
    await ctx.sleep(1)                  # emulated seconds, cancel-aware
    return {"outputs": {"jobStatus": "SUCCEEDED"}}

@override(pipeline="deploy-app", stage="Deploy to account B")
def skip_b(ctx):
    return {"context": {"note": "skipped"}}      # or {"error": "..."} to fail
```

## Authentication and authorization (opt-in)

Off unless `config/spinnaker/auth.yaml` exists: then Gate authenticates callers and a Fiat-like
model decides what they may do, with the answers Spinnaker 1.25.4 gives (cited per behaviour
in docs/FIDELITY.md, "Gate authentication and authorization"; code `auth.py`, `x509.py`).

```yaml
# auth.yaml (every key optional; at least one of basic / x509)
basic: true                    # gate-basic: HTTP Basic and form login on Gate's port
x509:                          # gate-x509: a TLS API port that requires client certificates
                               # (`x509: {}`, `x509:` or `x509: true`: all defaults; false: off)
  port: 8085                   # 0: a free port (GET /__spinnaker/auth says which)
  dir: x509                    # ca.pem, server.pem, server-key.pem (default spinnaker/x509)
  role_oid: 1.2.840.10070.8.1  # x509.role-oid: roles from this certificate extension; unset
                               # (Gate's default) ignores the roles `x509 issue --roles` writes
  required_roles: []           # x509.required-roles
fiat: true                     # false: authenticate only, everyone may do everything
admin_roles: [spinnaker-admins]
users:                         # Fiat's role provider; a password makes a basic/form user
  - {name: alice, password: alice-pw, roles: [devs]}
  - {name: jenkins@acme.test, roles: [deployers]}     # an x509 user: roles added to the cert's
service_accounts:              # runAsUser targets (Front50 service accounts)
  - {name: deploy-bot, memberOf: [deployers]}
accounts:                      # Kubernetes account permissions; absent = unrestricted
  target-a: {READ: [devs, deployers], WRITE: [deployers]}
allow_access_to_unknown_applications: false
enabled: true                  # false keeps the file but turns auth off
```

Application permissions are the application's Front50 `permissions` attribute, as Deck writes
it: seed them in `applications.yaml` (`- {name: checkout, permissions: {READ: [devs],
EXECUTE: [deployers], WRITE: [deployers]}}`) or send them in a `createApplication` task. An
application without roles is open to everyone; EXECUTE falls back to READ's roles; an
application Front50 does not know grants nothing.

**Authentication.**

| Method | Identity | Without valid credentials |
|---|---|---|
| `basic` (Gate's port): `Authorization: Basic`, or `POST /login` (form `username`, `password`) and the `SESSION` cookie; `/auth/logout` | `users[].name` | `302` to `<host>/login`, empty body, for every method (both of gate-basic's entry points are the login URL) |
| `x509` (the API port, TLS 1.2, client certificate required) | the certificate's e-mail SAN, else its CN; roles = that name, the role-OID lines, `users[].roles` | the TLS handshake fails (no or untrusted certificate); `required_roles` not met: `403 Access Denied` |
| x509 only, Gate's plain port | none | `403` `Access Denied` |

`/auth/user`, `/auth/loggedOut`, `/health`, `POST /webhooks/**` and the other `permitAll` paths
answer without credentials (`/auth/user` then `200` with an empty body). `GET /auth/user` is
Gate's `User` (`username`, `email`, `roles`, `allowedAccounts` = accounts with WRITE,
`authorities`, ...); `GET /auth/user/serviceAccounts` lists the usable service accounts.

**What is checked, and the answer when it fails** (the permission each upstream check needs):

| Request | Needs | Denied |
|---|---|---|
| `GET /applications` | READ per application | filtered |
| `GET /applications/{app}`, `.../pipelineConfigs[/{name}]`, `.../pipelines` | READ | `403`, `message: "403 "`, Front50/Orca body in `body`, `url` |
| `POST /pipelines` (save) | WRITE; each trigger `runAsUser`: the user holds all its `memberOf`, and it has EXECUTE | `400` `Access is denied` (after the save time) |
| `DELETE /pipelines/{app}/{name}` | WRITE | `403` relayed |
| `POST /pipelines/{app}/{nameOrId}` | READ only (Gate 1.21.0 checks no EXECUTE here) | `400` `"403 "` |
| `POST /pipelines/v2/{app}/{name}` | EXECUTE | `403` `Access is denied` |
| `GET /pipelines/{id}`, `.../evaluateExpression` | READ | `200` empty body (Gate swallows Orca's 403) |
| `PUT /pipelines/{id}/cancel`, `PATCH /pipelines/{id}/stages/{stageId}` | EXECUTE | `403` relayed |
| a `deployManifest` stage | WRITE on its account, for the execution's user | the stage TERMINAL: `Access denied to account <name>` |
| a `manualJudgment` with `requiredJudgmentRoles` (or `selectedStageRoles`) | one of the roles, for the judging user | the judgment is ignored (`judgmentStatus` reset, stage RUNNING) |

Executions record the caller: `trigger.user` (the body's `user` if given, as Gate keeps it),
`authentication: {user, allowedAccounts}` (always the authenticated caller), `canceledBy`,
`lastModifiedBy`; a `pipeline` stage's child runs as its parent's user.
`auth.run_as_identity(emu, trigger)` gives the identity of a trigger's `runAsUser` for code that
starts executions from automated triggers.

**Why was I denied?** Every denial and every request without valid credentials is journalled
(a failed x509 handshake too: request `TLS handshake`, the reason, e.g. `TLS handshake without
a client certificate`, plus a warning in the emulator's log)
(`spinnaker.auth.denied`, entity `spinnaker/auth/denials/<n>`: user, roles, the request, the
missing permission, the reason, the answer, the upstream check), and the answer carries an
`x-mockyard-auth` header with the same reason. `spinnaker/auth/users/<name>` shows each
caller's roles and permissions. Admin API: `GET /__spinnaker/auth` (configuration, x509 URL),
`GET /__spinnaker/auth/users/<name>` (who is this and what may they do: roles, admin,
allowedAccounts, READ/WRITE/EXECUTE per application, account permissions, service accounts),
`GET /__spinnaker/auth/denials` (since the last reset). `yard.spinnaker`: `whoami(user)`,
`auth_denials()`, `as_user(name, password)`, `as_cert(cert)`, `Spinnaker(url, auth=(name,
password))`, `Spinnaker(url, cert=...)`.

**Certificates** (the `openssl` CLI on this machine; the emulator only loads PEM files):

```sh
mockyard spinnaker x509 init --config config          # test CA + server cert in spinnaker/x509/
                                                      # and spinnaker/x509/auth.yaml.example
mockyard spinnaker x509 issue promoter@acme.test --roles deployers --config config --out certs
# -> certs/promoter@acme.test.pem, certs/promoter@acme.test-key.pem, certs/ca.pem
```

The roles in the certificate count only when `auth.yaml` sets `x509.role_oid` (as in the
example file); Gate's default leaves it unset, so `issue --roles` warns when it is not set
(or set to another OID). Without it, give the user its roles in `users:` instead.

The server certificate names `localhost`, `127.0.0.1`, `gate`, `spinnaker` and their
`mockyard-system` Service names (`--san` adds more). The CA files live in the config folder, so
the hub uses the same CA. In a Mockyard environment the `spinnaker` container listens on all
interfaces and its Service has port `8085` (`x509`): keep the default port, and clients in the
hub use `https://gate:8085` (the test backend's port-forward to this machine carries only the
emulators' HTTP ports, not 8085). Topology `spinnaker.client_certs` delivers client certificates
like the `kubeconfigs` Secrets:

```yaml
spinnaker:
  accounts: {target-a: target-a}
  client_certs:
    - {user: promoter@acme.test, roles: [deployers], namespace: promoter, secret: gate-x509}
```

`wire` (and `up`) issue them with the config folder's CA and apply Secret
`<namespace>/<secret>` (`kubernetes.io/tls`: `tls.crt`, `tls.key`, `ca.crt`); the same files stay
on this machine in `.mockyard/<env>/kubeconfig/spinnaker-x509/<namespace>.<secret>/`, re-issued
only when the CA or the entry changes. Python clients: build an `ssl.SSLContext` and
`load_cert_chain` (httpx 0.28 silently drops `cert=` when `verify` is a path).

Not modelled: OAuth2, SAML, LDAP, IAP and bearer tokens; Fiat's role sync, `legacyFallback`,
`CREATE`/`restrictApplicationCreation`, build-service and extension resources; permissions on
templates, application tasks and `/credentials`; account checks in patch/delete/find manifest
stages.

**Config changes and the x509 port.** A reload of `config/spinnaker/` (an edit under `serve`,
`mockyard config push` in an environment) starts, stops or rebinds the x509 listener to match
`auth.yaml` (port, host, the certificate files' contents); no restart is needed. The section's
status (`config-status/spinnaker`) says what happened (`x509_listener: started on ...`,
`rebound`, `stopped`, `error: ...`). `GET /__spinnaker/auth` shows `x509.listening` and
`x509.error`, and `warnings` (also in the component's health answer) when the port is enabled
but not listening, or, in an environment, when the `spinnaker` Service advertises 8085 while
`auth.yaml` does not enable x509.

## Gate endpoints

| Endpoint | Recording |
|---|---|
| `GET /applications`, `GET /applications/{app}` | gate-api/01, 09, 12, 13, 08 |
| `POST /applications/{app}/tasks`, `GET /tasks/{id}` | gate-api/10, 11 |
| `POST /v2/pipelineTemplates/create[?tag=]`, `POST /v2/pipelineTemplates/update/{id}` | gate-api/14, 18, 20, 24, 29, 30, 31 |
| `DELETE /v2/pipelineTemplates/{id}` | gate-api/26 |
| `GET /v2/pipelineTemplates[?scopes=]`, `GET /pipelineTemplates` | gate-api/15, 16, 32 |
| `GET /v2/pipelineTemplates/{id}[?tag=]`, `/versions`, `/{id}/dependents` | gate-api/17, 21, 22, 23, 27, 28, 39 |
| `POST /v2/pipelineTemplates/plan` | gate-api/33, 34, 35; expressions/07 |
| `POST /pipelines` | gate-api/06, 36, 62-65, 70, 71, visibility-timing.json |
| `GET /applications/{app}/pipelineConfigs[/{name}]` | gate-api/07, 37, 38, 67 |
| `DELETE /pipelines/{app}/{name}` | gate-api/68, 69 |
| `POST /pipelines/{app}/{nameOrId}` | gate-api/40, 41, 43-47, 66 |
| `POST /pipelines/v2/{app}/{name}` | gate-api/42 |
| `GET /pipelines/{id}`, `GET /applications/{app}/pipelines` | gate-api/48-55 |
| `PUT /pipelines/{id}/cancel` | gate-api/59-61 |
| `PATCH /pipelines/{id}/stages/{stageId}` | stages/wait/skip-remaining-wait/03, 04; stages/manual-judgment/*/04 (same endpoint) |
| `GET /pipelines/{id}/evaluateExpression` | gate-api/56; expressions/corpus-gate-evaluateExpression.json |
| `GET /credentials[/{name}]`, `GET /artifacts/credentials` | gate-api/02-05 |
| `POST /webhooks/webhook/{source}` | features/triggers/webhook-* (other types: 501) |
| `GET /executions?pipelineConfigIds=` | features/limit-concurrent/*/*-executions-by-config.json |
| anything else | `501` `{error, status, message, mockyard: {unimplemented: n}}`, entity `spinnaker/unimplemented/<n>` |

Admin API (`/__spinnaker`): `GET /healthz`, `POST /reset`, `POST /baseline`,
`POST /reconcile`, `POST /check` (body: template or pipeline -> report), `GET|PUT /hosts`
(artifact host mapping, above), `GET /applied
[?account=&execution=]`, `GET /echo[?execution=&type=]` (the last 5000 events kept),
`POST /echo/drain`, `GET
/executions/{id}/wait`, `GET /deployer/objects` (recording deployer), `GET|PUT /timing`.
An emulator bug answers a Gate-shaped `500` or makes the stage `TERMINAL` (`Mockyard emulator
error`).

## State files

| Entity | Content |
|---|---|
| `spinnaker/applications/<app>` | name, attributes |
| `spinnaker/templates/<id>` | id, name, tags, the stored template |
| `spinnaker/applications/<app>/pipelines/<name>` | the stored config |
| `spinnaker/executions/<id>` | application, pipeline, status, stage table, errors, then `execution` (full Orca JSON); coalesced to one write per 20 ms while running |
| `spinnaker/tasks/<id>` | application/template orchestrations |
| `spinnaker/applied/<account>/<namespace>/<kind>/<name>` | the ledger: execution, stage, manifest, `createdNamespace` |
| `spinnaker/echo/<n>-<type>` | one per delivery attempt: endpoint, event id, status, error, dropped |
| `spinnaker/unimplemented/<n>`, `spinnaker/accounts`, `config-status/spinnaker` | |

Journal kinds: `spinnaker.execution.*`, `spinnaker.template.*`, `spinnaker.pipeline.*`,
`spinnaker.application.*`, `spinnaker.applied[.deleted]`, `spinnaker.echo.delivery`
(correlation = execution id), `spinnaker.reset`.

**Reset** (control's reset protocol, where Spinnaker resets **before** GHES and mocks): cancel
running executions and interrupt their Clouddriver operations (waiting for them), delete every ledger object
through the Deployer (namespaces only when the emulator created them), wait (bounded by
`timing.delete_timeout`), clear executions, re-seed from `config/spinnaker/`; the baseline
step re-emits accounts, applications, templates and pipelines. An interrupted apply is
deleted too; a save still waiting when the reset runs is answered but not stored.

## Stage updates (`PATCH /pipelines/{id}/stages/{stageId}`)

What Deck sends for "Skip remaining wait" (`{"skipRemainingWait": true}`) and for judgments.
The body is merged into the stage context (appended; the next evaluation pass rebuilds the map
in HashMap order), `lastModifiedBy: "anonymous"` is added (also with an `X-SPINNAKER-USER`
header: the capture had no auth) and the stage gets `lastModified {user, allowedAccounts,
lastModifiedTime}` after `requisiteStageRefIds`; the answer is 200 with the execution. A running
task sees the new context the next time it looks (a wait: within a second); a stage type can
react at once through `StageType.on_update` (as `manualJudgment` does: the answer is applied
about 0.3 s after the PATCH). Unknown execution:
404 `Pipeline not found (id: x)`; unknown stage: the execution unchanged (both assumed).

## `yard.spinnaker`

`Spinnaker(url)` in `mockyard.testing.facades`: `ensure_application`, `save_template`,
`save_pipeline` (waits until readable), `trigger(app, pipeline, parameters, v2=)` ->
`SpinnakerExecution`, `execution(id)`, `executions(app, pipeline=, statuses=)`,
`wait_for_execution(app, pipeline=, excluding=, timeout=, expected_status=)`, `cancel`,
`update_stage(execution_id, stage_id, values)`, `skip_wait(execution_id, stage_name)`,
`wait_for_judgment(execution_id, stage=None, timeout=)`, `judge(execution_id, stage,
"continue"|"stop", input=None)`,
`check(doc)`, `applied(account=)`, `echo(execution=)`, `fault(...)`, `clear_faults()`,
`calls(...)`, `map_hosts({host: target})`, `url`; `as_user(name, password)` (basic) and
`as_cert(cert, key=None, ca=None, url=None)` (x509: Gate calls go to the x509 port with that
client certificate, admin calls to the plain port; `cert` is an `x509.ClientCert`, the files
of `x509 issue`, or the folder an environment writes for `spinnaker.client_certs`; `url`
defaults to the port the emulator reports, right for `serve` and the local backend; the
cluster backend forwards no x509 port, so forward one, `kubectl -n mockyard-system
port-forward svc/spinnaker 18085:8085`, and pass `url="https://127.0.0.1:18085"`). An execution has `status`,
`data`, `refresh()`, `stages(name=, type=)`, `stage(name)`, `assert_stage(name, status=)`,
`wait()`, `events()` (Echo deliveries), `applied(account=)`.

## Faults and the call journal

Gate takes the faults every service shares (docs/runtime.md, "Service capabilities"; keys in
docs/mocks.md, "Faults"): `PUT /__spinnaker/faults`, `yard.spinnaker.fault(...)`,
`mockyard fault add spinnaker ...` (`gate` works as the name too). For "Gate started the
execution but the answer was lost" use `drop: true` or `delay_after_ms` on
`POST /pipelines/{app}/{name}`. An injected `status` without `body` answers like Gate itself:
the error JSON `{timestamp, status, error, message}` (message = the status phrase) with the
recorded Gate headers. No load balancer is modelled in front of Gate: for an ingress-shaped
502 or 504 give the fault a `body` and `headers`. There are no presets.
`GET /__spinnaker/calls?method=&path=&status=&after=` (`yard.spinnaker.calls()`,
`mockyard calls spinnaker`) lists the newest 500 Gate requests since the reset; injected
faults are journaled as `spinnaker.fault.injected`. A reset clears both.

## Pipeline features (golden capture 3)

Recorded in `fixtures/spinnaker/1.25.4/features/`, replayed by `tests/spinnaker/test_features.py`.

**`limitConcurrent`.** A trigger while another execution of the same pipeline config is
RUNNING answers 202 as usual; the new execution is stored `NOT_STARTED` (no startTime, stages
without tasks), gets no Echo event, and starts about 0.2 s (`timing.start_waiting`) after the
running one ends, whatever its status. `keepWaitingPipelines: false`: when the running one ends,
the newest waiting one starts and older waiting ones are CANCELED by `spinnaker` (Orca's
"superceded" reason, one `orca:pipeline:failed`); `true`: they start one at a time, oldest
first. A trigger that arrives while the chosen one's start is pending (the 0.2 s) queues behind
it, as Orca handles the earlier `StartExecution` first: the chosen one runs, and when it ends
its `keepWaitingPipelines` decides among the newer ones (so an older execution never runs after
a newer one). Canceling a waiting one (also one whose start is pending) makes it CANCELED at
once (one event; a second one when its turn comes, which then passes the turn on). The queue is
per pipeline config, lives with the executions (a reset clears it), and the execution's state
entity shows `waiting {reason, behind, keepWaitingPipelines}` from the trigger on. An **absent**
field means false for a plain config and, for a v2 templated config, the template's value, else
the instance's, else **`limitConcurrent: true`**, `keepWaitingPipelines: false` (recorded). This
changed with this release: a templated pipeline that omits `limitConcurrent` in both template
and instance now queues a second trigger; the reference and stand-in templates set `false`.

**Triggers and notifications.** Declared triggers do not change manual executions; declared
notifications are copied onto the execution and never sent: the Echo REST events already carry
the same pipeline and stage events, so point an `echo.yaml` endpoint at a test receiver instead.
Only `webhook` triggers fire: `POST /webhooks/webhook/{source}` always answers
`{eventProcessed: true, eventId}`; each enabled webhook trigger with that `source` whose
`payloadConstraints` match (every key present, value found as a regex) and, with
`expectedArtifactIds`, one of whose expected artifacts matches a payload artifact starts its
pipeline 0.3 s later with `trigger.payload` (the body), `trigger.parameters` (its `parameters`),
`trigger.artifacts` (its `artifacts`) and `user: [anonymous]`. Other trigger types (docker, git,
jenkins, cron, pubsub, pipeline...) are never fired; fire one by hand by triggering through Gate
with that type and the fields the event would carry, e.g.
`yard.spinnaker.trigger(app, name, type="docker", tag="1.2.3", account=..., repository=...,
artifacts=[{"type": "docker/image", "name": ..., "reference": ...}])`.

**Expected artifacts.** Pipeline `expectedArtifacts` are bound when the execution is created
(every trigger path): a unique match among the trigger's artifacts (type, name, version,
location and reference of `matchArtifact` as whole-value regexes), else with `usePriorArtifact`
one of the latest execution's artifacts, else with `useDefaultArtifact` the default artifact.
Expressions in them see the trigger, so a default artifact can carry
`${ trigger.parameters['tag'] }`; one that fails to evaluate stays as written. Expressions in
`matchArtifact` are evaluated before matching only for v2 and webhook triggers, against the
parameters given (no defaults). One left as written is no regex to Java, so the execution fails
at startup (`Failed on startup: Illegal repetition near index ...`): always on a direct trigger.
A **template's** `expectedArtifacts` are bound on every trigger path, and an instance's own are
ignored (a direct trigger still adds what they bind to `trigger.artifacts`). On a direct trigger a
stage that reads `trigger.artifacts` sees `${templateVariables.x}` in them unevaluated, and fails
to evaluate it; use `v2=True` for such a template.
Unbound: Gate answers `400 "400 "` (a v2 trigger still 202, with the execution's ref) and stores a
TERMINAL execution canceled by `system` whose `cancellationReason` says which (`Failed on startup:
Unmatched expected artifact ...`). Bound
artifacts are consumed by `manifestArtifactId` (deployManifest, patchManifest, runJob),
`requiredArtifactIds`/`requiredArtifacts`, bakeManifest `inputArtifact: {id, account}` and
`consumeArtifactId`. Required artifacts are swapped in as Clouddriver 7.3.3 does: docker images
into the containers of Deployments, DaemonSets, ReplicaSets, StatefulSets, Jobs and CronJobs
(matched by image name without tag) and Pods (exact image), versioned ConfigMap/Secret names,
HPA targets; **never into a Rollout or another custom resource**, so a required docker image for
a Rollout fails the deploy (`The following required artifacts could not be bound`).

**Stage timeouts.** `stageTimeoutMs` (a number; `overrideTimeout` is Deck's flag) is checked
only when a task runs again, as Orca does: a judgment (polled every 15 s) with 20 s fails at 30 s,
a 120 s wait with 20 s waits 120 s and then fails, the stability wait (5 s polls) fails at the
first poll past the limit. The stage fails with `TimeoutException` `Stage <name> timed out after
<elapsed>` (FAILED_CONTINUE with `continuePipeline`; SUCCEEDED with `markSuccessfulOnTimeout`).
`waitForManifestToStabilize` otherwise ends after 30 minutes, `waitOnJobCompletion` after 120.

**Rollouts.** With or without a Rollouts controller, Clouddriver 7.3.3 reports a Rollout stable
as soon as it is applied: deployManifest succeeds while the canary is paused or the pods are not
ready (features/rollouts-controller). Watch the Rollout itself to know when it is done.

## Checking a template

```sh
mockyard spinnaker check examples/standin/template.json
```

lists each stage and expression as supported or not plus unsupported features and warnings
(options the emulator ignores), `WILL FAIL` lines for configurations real Spinnaker 1.25.4
accepts and fails at runtime (a `runJobManifest` without `alias: runJob`; a
`manifestArtifactId`, `requiredArtifactIds`, `requiredArtifacts[].expectedArtifactId`,
`inputArtifact.id` or `consumeArtifactId` that no `expectedArtifacts` entry of the pipeline or
a stage declares; exit code 1 like an unsupported part; the first line then says `runs, but
WILL FAIL (n below)`), with `--config` (and in `POST /__spinnaker/check`) also `WILL FAIL
(with this configuration)` for an artifact account the stage fetches with that is not
configured (`artifacts.yaml`, `accounts.yaml`, the GHES defaults), warnings for a bake input
account that is not configured, an unconfigured default artifact account, and a
`manifestArtifactId` without `manifestArtifactAccount` whose expected artifact names no
account (the bound artifact must carry one, else `No manifest artifact account was
specified.`), and notes (declared triggers and whether the emulator fires them,
notifications, expected artifacts, required artifacts). The same report is
`POST /__spinnaker/check`. The pipelines of the three toy tools of the November evaluation are
in `tests/spinnaker/inputs/toy/`.

**Clouddriver operations outlive their stage.** A `deployManifest`'s operation (the kato
task) is not interrupted when the stage is CANCELED because a parallel branch failed: every
manifest is still applied and recorded in the ledger, as in
`failures/deploy-namespace-missing` (deployA CANCELED, all four objects created). Only a reset
interrupts it.

## Conformance tests

`tests/spinnaker/test_conformance.py` replays every recorded scenario through the emulator on a
virtual clock and compares the final execution, the per-stage status sequence of the polls,
webhook requests, Echo events and Gate exchanges after `normalize.py`; waivers (with reasons)
are only in `conformance.py`. Session-2 groups: every case of `stages/check-preconditions/`
(except `cluster-size`, refused), `stages/wait/`, `stages/manual-judgment/`,
`stages/patch-manifest/`, `stages/delete-manifest/`, `stages/find-artifacts-from-resource/`,
`stages/pipeline/` (parent and child: final JSON, polling, Echo, listing),
`stages/bake-manifest/` (the kustomize tree served by the GHES emulator over git) and the
whole `stages/composite/` template, success and mid-pipeline failure
(`test_stage_case`; the recording deployer starts with the capture's `before-objects`;
recorded interactions after the trigger, i.e. GET/PATCH/cancel, are replayed and their answers
compared; objects after the run compared with `run-objects-<ns>.yaml`, the ledger with the
deployer). `overlay-first-bake-timeout` is a capture artefact (not replayed; see
`test_bake.py`). Bake cases need `git` and a kustomize (or `kubectl kustomize`).
`-rA` prints the per-group counts (`test_report`).

## Known deviations

* HTTP clients write `Host` first (h11); OkHttp writes it after the body headers.
* Java `HashSet<Artifact>` orders (`createdArtifacts`, `boundArtifacts`) and live-object
  order are not reproduced (insertion order).
* OkHttp's extra connection retries on dropped Echo connections are not reproduced.
* `kinds` default: every kind allowed.
* The recording deployer's apply is a three-way merge for maps (what the previous apply set
  and the new manifest dropped is removed, other writers' fields stay); lists come whole from
  the new manifest (kubectl merges named lists item by item). Patch semantics in `patching.py` cover maps, `null` deletes
  and the common strategic merge keys, not every type's `patchMergeKey`.
* Orca's race between parallel synthetic stages and `ContinueParentStage` (a parent finishing
  0.1 s or 5 s after its children) is decided by emulated completion times: identical
  children finish together, so the parent follows after 0.1 s.
* Live objects from the RecordingDeployer lack server defaults (`clusterIP`, status, ...).
* limitConcurrent: Orca may send `StartWaitingExecutions` again for a repeated
  `CompleteExecution` (with `keepWaitingPipelines: false` that can cancel older waiting
  executions while the next one runs); the emulator decides the queue once per completion.
* A stage timeout's elapsed time depends on the emulated task durations (a stability wait
  recorded as failing after 49 s fails after about 46 s).
