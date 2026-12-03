# Stand-in release API (`mockyard.standin`)

A small service that plays the owner's release backend in Mockyard's own end-to-end tests. It
is deliberately minimal (in-memory state, one replica, no UI), but it uses **every integration
path the real backend uses**, so a harness that releases it correctly is verified for the real
one:

* GHES App webhooks in, App authentication (JWT -> installation token), REST reads and a PR
  comment out;
* Spinnaker Gate: application, v2 pipeline template, templated pipeline save, trigger;
* the pipeline's synchronous `webhook` stage calling back;
* Echo REST events;
* Argo Rollouts notifications from every target cluster, and direct reads of the Rollouts in
  each target with the cluster-admin kubeconfig and its named contexts.

It is **not** a model of the real backend's business logic, does not persist anything, and
does not create Jenkins jobs (the real backend does; `JenkinsHook` in
`src/mockyard/standin/service.py` is the marked extension point, called once per release
after the GHES reads and before Spinnaker is touched).

Code: `src/mockyard/standin/` (`config.py`, `service.py` flow and state, `releases.py`
model, `gate.py`, `github.py`, `jwt.py`, `echo.py`, `kube.py`, `outbound.py`, `app.py`).
Run: `python -m mockyard.standin --config standin.yaml [--host H] [--port P] [-v]`.
Examples: `examples/standin/`. Tests: `tests/standin/`.

## Flow

```
 dev merges PR ──> GHES ──pull_request closed+merged──> POST /github/webhook   (HMAC checked,
                                                         │                    once per GUID)
                   GHES <──JWT, ghs_ token, GET pull/commit/branch──┤  release: received
                                                         │
                   Gate <──GET/POST application, template,  ────────┤  pipeline_ready
                           POST /pipelines, poll config until visible
                   Gate <──POST /pipelines/{app}/{name} (parameters)─┤  triggered (execution id)
                                                         │
   pipeline webhook stage ──> POST /spinnaker/webhook-stage ────────┤  webhook_stage_called
   Echo ──> POST /spinnaker/events (pipeline/stage starting|complete|failed)
   deployManifest -> targets                             │           deploying
   target Rollouts controller ──> POST /rollouts/{cluster}  (step-completed/completed/aborted)
   reconciler ──GET rollouts (kubeconfig context per target)──> target API servers
                                                         │
          execution SUCCEEDED  AND  every target's Rollout Healthy ──> rolled_out
          any failure (Gate, webhook stage, pipeline, abort, context, timeout) ──> failed
                   GHES <──POST issues/{n}/comments  "Deployed <sha> to target-a, target-b"
```

## Release state machine

`received -> pipeline_ready -> triggered -> webhook_stage_called -> deploying -> rolled_out`,
and `failed` from any non-final state. States only move forward: events arrive out of order
(the capture shows a stage's `starting` before the pipeline's `starting`, and the
webhook-stage call can beat the trigger's answer), so a later signal never regresses a
release. `rolled_out` and `failed` are final; later events are still recorded in the timeline.

| State | Entered when |
|---|---|
| `received` | a merged PR into the default branch (or, with `github.release_on_push`, a push to it) |
| `pipeline_ready` | application ensured, template created/updated, pipeline saved **and readable** |
| `triggered` | Gate answered the trigger with the execution id |
| `webhook_stage_called` | the pipeline's webhook stage called `/spinnaker/webhook-stage` |
| `deploying` | a `deployManifest` stage event, the webhook stage's `complete`, pipeline success, or a Rollouts notification |
| `rolled_out` | the execution `SUCCEEDED` **and** every target's Rollout is Healthy (below) |
| `failed` | Gate error, injected webhook-stage failure, pipeline `TERMINAL`/`CANCELED`, a Rollout abort, a kube context/kubeconfig error, or `release_timeout` |

Pipeline success alone is never enough: real Spinnaker reports `deployManifest` success
before the Rollout is healthy. A Rollout counts as Healthy when `status.phase == Healthy`,
`status.observedGeneration` equals `metadata.generation`, and `status.stableRS ==
status.currentPodHash`. `rollouts: []` checks every Rollout in the namespace (at least one
must exist); otherwise the named ones.

Per cluster (`clusters.<name>`): `status` (`pending`, `progressing`, `healthy`, `degraded`,
`aborted`, `error`), `phase`, `current_step`, `stable_hash`, `canary_hash`, per-Rollout
details, the notifications received (`steps_completed`, `notified_completed`,
`notified_aborted`), `error` and `checked_at`.

A wrong or missing context name, a kubeconfig that cannot be read, or a context pointing at a
missing cluster/user fails the release at once with a message such as
`target-b: kube context 'target-b' not found in kubeconfig /etc/standin/kube/config
(contexts: target-a, kind-target-b)`; `/healthz` reports the same per context. API errors
from a reachable cluster are retried until `release_timeout`.

Every inbound event (webhook, webhook-stage call, Echo event incl. duplicates, Rollouts
notification) and every outbound step is appended to the release's `timeline` with a
timestamp. Echo duplicates (same `eventId`) are recorded with `duplicate: true` and change
nothing. Echo events for an execution id the stand-in does not know yet are correlated by
`trigger.parameters.releaseId`, else buffered and applied when the trigger answer arrives.
Rollouts notifications are attributed to the newest active release that targets that
cluster.

## Check run per release

With `github.check_run: true` (the default) the stand-in reports each release through the GHES
Checks API, as the real backend does: a check run named `github.check_name` (default
`mockyard-release`) is created `in_progress` on the release's commit when the release starts,
its summary is updated as the clusters progress, and it is completed `success` when the release
is `rolled_out` or `failure` with the reason otherwise. The GitHub App needs `checks: write`
(the example configs grant it). A GHES error on these calls is written to the release timeline
and never fails the release; after a 403, 404 or 422 the stand-in stops trying for that release.
In tests, `yard.github.wait_for_check(repo, sha, name="mockyard-release", conclusion="success")`
waits for it, and the pull request's state file shows it under `checks:`.

## Endpoints

| Method and path | Does |
|---|---|
| `POST /github/webhook` | App webhook. `X-Hub-Signature-256` required when `webhook_secret` is set (401 otherwise). `ping`; `pull_request` `closed` + `merged` into the default branch starts a release (202); `push` to the default branch when enabled; everything else 200 `outcome: ignored` with the `reason`. A GUID seen before answers 200 `duplicate` (redeliveries start nothing). JSON or form (`payload=`) bodies. A second trigger for a `repo@sha` that already has a non-failed release is ignored. |
| `GET /github/deliveries` | every delivery with its outcome, reason, release, redeliveries |
| `POST /spinnaker/webhook-stage` | the pipeline's webhook stage. Release id from `releaseId`/`release` in the body or `X-Release-Id`; unknown: 404. Answers `{accepted, release, sha, repo}`; with failure injection the configured status and the release fails |
| `POST /spinnaker/events` | Echo REST events (plain, `wrap: true` or `flatten: true`) |
| `POST /rollouts/{cluster}` (also `POST /rollouts`) | Argo Rollouts notifications. Cluster from the path, else `X-Mockyard-Cluster`, else the body; a header/path mismatch is recorded. Unknown cluster: 404 |
| `GET /releases`, `GET /releases/{id}` | summaries; the full release (state, reason, GHES data, pipeline, execution with stages, webhook stage, clusters, comment, timeline) |
| `GET /unmatched` | events that matched no release (bad signatures, unknown executions, notifications with no active release) |
| `GET /healthz` | always 200: `ok`, `problems`, per-context kubeconfig check, template check, JWT mode, counts |
| `POST /admin/reset` | cancel in-flight work, clear all state and caches, restore failure injection to config |
| `GET/POST /admin/config` | `{"webhook_stage_fail": bool, "webhook_stage_status": int}` failure injection |
| `POST /admin/reconcile` | run one reconcile pass now |

Logs: one JSON object per line on stderr (`mockyard.serve.logs`), one line per inbound event
and per outbound attempt (target, method, URL, status, attempt, ms).

## Configuration

YAML file (`--config` or `$STANDIN_CONFIG`) plus environment overrides
`STANDIN_<SECTION>__<KEY>=<yaml value>` (`STANDIN_GITHUB__APP_ID=301`,
`STANDIN_KUBE__TARGETS='[{account: a, context: ctx-a}]'`). Unknown keys are errors naming the
key. Relative paths are relative to the config file. Full example:
`examples/standin/standin.yaml`.

| Key | Default | Meaning |
|---|---|---|
| `listen.host`, `listen.port` | `0.0.0.0`, `8080` | |
| `public_url` | `http://standin:8080` | base URL as Spinnaker reaches the stand-in (`callbackUrl` = `<public_url>/spinnaker/webhook-stage`) |
| `public_url_targets` | null | as the target clusters reach it (informational; the notification ConfigMap carries it) |
| `github.api_url` | `http://ghes/api/v3` | REST base as the stand-in reaches GHES |
| `github.web_url` | `http://ghes` | web/raw base as **Spinnaker** reaches GHES (manifest URLs) |
| `github.app_id`, `github.private_key_path` | `1`, null | App id; PEM key (PKCS#1 or PKCS#8) to sign JWTs |
| `github.webhook_secret` | null | HMAC secret (signature required when set) |
| `github.release_on_push`, `github.comment_on_finish` | false, true | |
| `gate.url`, `gate.application`, `gate.application_email` | | |
| `gate.template_id`, `gate.template_path` | `standin-release`, `template.json` | the template file's `id` is replaced by `template_id` |
| `gate.pipeline_name` | `deploy-<repo>` | |
| `gate.visibility_timeout`, `gate.poll_interval` | 60, 0.5 | waits for a saved config / created application / task |
| `gate.poll_execution` | false | also poll `GET /pipelines/{id}` (fallback; Echo is primary) |
| `kube.kubeconfig` | `/etc/standin/kube/config` | reloaded when the file changes |
| `kube.namespace`, `kube.rollouts` | `app`, `[]` | where the Rollouts are read; which |
| `kube.targets[]` | `target-a`, `target-b` | `account` (Spinnaker), `context` (kubeconfig, default = account), `cluster` (notification name, default = context), `namespace` |
| `manifest_path` | `manifests/rollout.yaml` | |
| `http.timeout`, `http.retries`, `http.backoff` | 10, 2, 0.2 | every outbound call; retries on transport errors and 502/503/504 (not for the trigger, application/template creation, or PR comments) |
| `reconcile_interval`, `release_timeout` | 2, 1800 | seconds |
| `webhook_stage.fail`, `webhook_stage.status` | false, 500 | failure injection default |
| `notify_url` | null | POST `{release, repo, sha, state, reason}` here when a release finishes (an outside system the backend reports to); the outcome is a `notify` or `notify_failed` timeline entry, never a release failure |

**HTTPS.** Every outbound call uses httpx, which verifies `https://` URLs with the file
`SSL_CERT_FILE` names (default: certifi's roots). In a cluster the deployment mounts
ConfigMap `mockyard-ca` and points `SSL_CERT_FILE` at its `ca-bundle.pem`
(`examples/reference/k8s/standin-https.yaml`; docs/tls.md, "In a cluster"); then
`github.api_url: https://ghes.acme.test/api/v3` and a `notify_url` on a mock's claimed
hostname work as written. The reference scenario's HTTPS variant does exactly that
(docs/reference-scenario.md).

**JWT.** Always RS256-structured (`{"alg":"RS256","typ":"JWT"}`, `iat` = now - 60, `exp` =
now + 540, `iss` = App id). With `private_key_path` it is signed in pure Python
(RSASSA-PKCS1-v1_5/SHA-256 with a minimal DER reader; no `openssl`, no new dependency), and
verifies with the GHES emulator's strict-mode checker. Without a key the signature is a
placeholder, which the emulator accepts unless `auth.strict: true`. JWT times and the token
cache use the real wall clock; the injectable `Clock` only drives release timing.

**Template variables.** The stand-in offers `manifestRepoUrl` (`<web_url>/<owner>/<repo>`),
`manifestRef` (the merge commit), `manifestPath`, `manifestUrl`, `repo`, `callbackUrl`,
`namespace`, `application`, `accounts`, and `accountA`, `accountB`, ... and `namespaceA`,
`namespaceB`, ... (`kube.targets[].namespace`, default `kube.namespace`) by target position,
and sends **only those the template declares**; a declared variable without a value and
without `defaultValue` fails the release before Gate is called. Trigger parameters:
`releaseId`, `repo`, `sha`, `pr` (strings). The example template
(`examples/standin/template.json`) builds the manifest as an `http/file` artifact from
`<manifestRepoUrl>/raw/<manifestRef>/<manifestPath>`, the GHES emulator's raw URL at the exact
commit (the recorded template used Gitea's `/raw/commit/<sha>/`); a `github/file` artifact
would need a GitHub artifact account in Spinnaker and has no recording.

## Deploying it in the hub

`examples/standin/`:

* `config/` — GHES emulator config: org `acme`, repo `acme/release-app` seeded with
  `manifests/rollout.yaml` (Rollout with an Istio canary, Services, VirtualService), App 301
  `release-bot` (events `push`, `pull_request`; secret `whsec-standin`; webhook pointing at
  the stand-in's Service).
* `standin.yaml` — stand-in config for the hub; `template.json` — the v2 template.
* `k8s/standin.yaml` — Namespace `app`, Deployment `release-api` (image: the emulator image,
  `python -m mockyard.standin`), ConfigMap mount for `standin.yaml` + `template.json`, the
  `target-kubeconfig` Secret (created by `mockyard up` from `kubeconfigs:`, contexts
  `target-a`/`target-b`, docs/topology.md) mounted at `/etc/standin/kube/config`, and two
  Services on the same pods: `release-api` (GHES webhooks, the webhook stage, Echo) and
  `rollouts-sink` (the targets' notifications). They match the `release-api` and
  `rollouts-sink` exposes of `examples/topologies/three-cluster.yaml`; the notification
  ConfigMap (`examples/topologies/setup/rollouts-notifications.yaml`) posts to
  `${expose.rollouts-sink.url}/rollouts/${cluster}` with `X-Mockyard-Cluster`. Run
  `mockyard wire` after applying.
* `k8s/echo-rest-endpoint.yaml` — the Echo `rest.endpoints` entry (unwrapped) pointing at
  `/spinnaker/events`.

Hub hostnames for GHES and Gate in `standin.yaml` are placeholders until the emulator pod's
Services exist (M2).

## Calls made, and the recording each follows

Recordings are under `fixtures/spinnaker/1.25.4/` (Spinnaker 1.25.4, captured by
`pocs/golden/`). The tests' fake Gate replays these bodies (`tests/standin/data/
gate-shapes.json`, regenerated by `tests/standin/make_shapes.py`, checked against the capture
by `test_shapes.py`).

| Call | Handling | Recording |
|---|---|---|
| `GET /applications/{app}` | 200 exists, 404 absent | `gate-api/12-application.json`, `08-application-unknown.json` |
| `POST /applications/{app}/tasks` (`createApplication` job) | `{"ref": "/tasks/<id>"}` | `gate-api/10-create-application.json` |
| `GET /tasks/{id}` until terminal | `status: SUCCEEDED` | `gate-api/11-create-application-task.json` |
| `GET /applications/{app}` until 200 | | `gate-api/12` (saving into an unknown application "succeeds" but the application never appears: `06`, `07`, `09`) |
| `GET /v2/pipelineTemplates/{id}` | 200 / 404 (Front50 error relayed as a string in `body`) | `gate-api/17-template-get.json`, `28-template-get-unknown.json` |
| `POST /v2/pipelineTemplates/create` | **HTTP 200 even on failure**: the task body's `status` (`SUCCEEDED`/`TERMINAL`) and its `exception` variable decide | `gate-api/14-template-create.json`, `24-template-create-duplicate.json` |
| `POST /v2/pipelineTemplates/update/{id}` | same | `gate-api/18-template-update.json` |
| `GET /applications/{app}/pipelineConfigs/{name}` | existing config's `id` (so the save replaces it) | `gate-api/38-pipeline-config.json`; not-found shape not recorded: 404, 204 and empty 200 all mean absent |
| `POST /pipelines` (templated pipeline) | 200, empty body; 400 with `message` | `gate-api/36-save-templated-pipeline.json`, `62-save-unknown-template.json`, `65-save-no-name.json` |
| `GET .../pipelineConfigs/{name}` until it carries the saved variables | | `gate-api/visibility-timing.json` (visible ~0.3 s after the save returned) |
| `POST /pipelines/{app}/{name}` (`type: manual`, `user`, `parameters`) | 202 `{"ref": "/pipelines/<id>"}`; 404 / 400 | `gate-api/40-trigger-by-name.json`, `45`, `46`, `66`; reference run `reference/04-run1-trigger.json` |
| `GET /pipelines/{id}` (only with `poll_execution`) | `status`, `stages[].refId/status` | `gate-api/54-execution-get.json`, `reference/run1-final.json` |
| Echo events in | see `echo.py` | `reference/run1-echo-events.json`, `failures/deploy-namespace-missing/run-echo-events.json` |
| Webhook stage in | body = the template's evaluated `payload`, `customHeaders` as headers | `reference/run1-webhook-requests.json` |

GHES (docs/ghes.md, GHES 3.16 description): `GET /repos/{o}/{r}/installation` (JWT, only
when the payload has no `installation`), `POST /app/installations/{id}/access_tokens` (JWT;
cached until a minute before `expires_at`; a 401 drops it and retries once),
`GET /repos/{o}/{r}/pulls/{n}`, `GET /repos/{o}/{r}/commits/{sha}`,
`GET /repos/{o}/{r}/branches/{default}`, `POST /repos/{o}/{r}/issues/{n}/comments`.

Kubernetes (per target, through the kubeconfig context): `GET
/apis/argoproj.io/v1alpha1/namespaces/{ns}/rollouts` or `.../rollouts/{name}`, bearer token
or client certificate, CA from `certificate-authority(-data)` (TLS verification on unless
`insecure-skip-tls-verify`).

## What a Spinnaker emulator must get right for this client

* Template create/update answer HTTP 200 with a finished task; failures are `status:
  TERMINAL` with `variables[key=exception].value.details.errors`.
* `POST /pipelines` answers before the config is readable; a later read returns it with
  `id`, the saved `variables` unchanged, `updateTs`. A save carrying `id` replaces the config.
* Trigger: 202 with `ref: /pipelines/<id>`; parameters land in `trigger.parameters`.
* Echo: `eventId` per event; `content.execution` embedded in every event (with `stages`
  carrying `id`, `refId`, `type`, `status` and `trigger.parameters`); stage events name
  `content.stageId` and `content.name`; no causal ordering guarantee.
* The execution can end `TERMINAL` while another stage is still `RUNNING`
  (`failures/deploy-namespace-missing/run-final.json`: `deployA` RUNNING, `deployB` TERMINAL).

## Tests

`tests/standin/` (hermetic, no cluster): the real GHES emulator in-process with
`examples/standin/config`, the App's webhook pointed at the stand-in; the fake Gate; a fake
Kubernetes API serving Rollouts for two clusters behind contexts `target-a`/`target-b`
(per-cluster bearer tokens); a `SpinnakerDriver` playing the webhook stage and the recorded
Echo events with ids substituted. Scenarios: merge -> `rolled_out` + PR comment; pipeline
success with one Rollout not Healthy (also Healthy-but-unobserved) -> stays `deploying`,
then times out naming target-b; webhook-stage failure injection; the recorded pipeline
failure; duplicate and out-of-order Echo events; events before the trigger answer;
redelivered webhook; signatures and ignored events; unknown kube context; Gate save not yet
visible (retried; second release updates by id); save never visible; Rollout abort; reset;
push routing and dedupe; JWT signing (PKCS#1/PKCS#8, verified by the emulator's checker);
kubeconfig parsing; Echo parsing (plain, wrapped, flattened); execution polling fallback;
`notify_url` over HTTPS with and without the CA in `SSL_CERT_FILE`.
