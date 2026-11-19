# Golden capture 3: pipeline features of real Spinnaker 1.25.4

Third recording session against the real Spinnaker 1.25.4 stack of `pocs/golden/` (same images as
sessions 1 and 2: Gate 1.21.0, Orca 2.19.0, Clouddriver 7.3.3, Front50 0.26.2, Echo 2.15.0,
Rosco 0.24.0; Kind under Podman on arm64, Spinnaker images under amd64 emulation), plus the
Argo Rollouts v1.8.3 controller (`quay.io/argoproj/argo-rollouts:v1.8.3`, checksum-verified arm64
archive). Running image IDs: `fixtures/spinnaker/1.25.4/features/versions/pods-image-ids.json`.

Everything is under `fixtures/spinnaker/1.25.4/features/` (abbreviated `F/` below); scripts are
`pocs/golden/t_concurrency.py` ... `z_auth.py` with helpers in `features.py` (several executions
per case, a 1 s background watcher writing `<label>-polling.json`, `<label>-snapshots/`,
`<label>-final.json`, `<label>-echo-events.json` per execution). Slimmed like session 2
(`slim.py --only features/`: Echo files keep only `/echo/plain/`, polling files keep
status-changing polls); raw recordings are in `pocs/golden/out/raw/features/` of the capture
worktree (git-ignored). The folder is not enumerated by the conformance tests, which still pass
(970 passed, 2 skipped).

Stack changes for this session: the capture worktree's `manifests/spinnaker-golden.yaml` lists
`job` in both accounts' `kinds` (Clouddriver 7.3.3 refuses kinds not listed); the Rollouts
controller was installed with `y_rollouts.py install`. The six scripts ran in parallel; the VM
was held for 19 minutes (stack up 6 min, captures 14 min, teardown 1 min).

Timestamps in executions are epoch milliseconds. "Hold" below is a manual judgment stage the
capture answered, so the capture decided when each execution ended.

## 1. `limitConcurrent` and `keepWaitingPipelines`

**A second trigger while one runs waits.** Gate answers the second trigger exactly like the
first: `202 {"ref": "/pipelines/<id>"}`. The waiting execution is stored at once and is visible
everywhere with `status: "NOT_STARTED"`, `buildTime` set (trigger time), `startTime: null`,
`endTime: null`, `canceled: false`, every stage `NOT_STARTED` with no tasks. There is no
dedicated "waiting"/"queued" field: `NOT_STARTED` with `startTime: null` is the only marker;
`limitConcurrent: true` and `keepWaitingPipelines` are copied onto the execution. It appears in
`GET /applications/{app}/pipelines` (default and with `statuses=...NOT_STARTED`), in
`GET /executions?pipelineConfigIds=` and in `GET /pipelines/{id}` (newest first in the lists).
Echo sends nothing for it while it waits. When the running one ends, the waiting one starts
within about 0.2 s (`startTime` = the moment it starts, `buildTime` unchanged), then runs normally
and gets the usual Echo events. Evidence: `F/limit-concurrent/second-trigger-waits/`
(`09-b-waiting-b.json`, `05-b-waiting-app-executions.json`, `15-b-started-b.json`).

**It also starts when the first ends TERMINAL or CANCELED.** Judgment `stop` (TERMINAL) and
`PUT /pipelines/{id}/cancel` on the running one both start the waiting one immediately.
`F/limit-concurrent/first-ends-terminal/`, `F/limit-concurrent/cancel-running-while-one-waits/`
(the cancelled one: `canceled: true`, `canceledBy: "anonymous"`, `cancellationReason` = the
`reason` query parameter; two `orca:pipeline:failed` Echo events, the second with status
CANCELED).

**`keepWaitingPipelines: false` (purge).** With A running and B waiting, triggering C does not
touch B: both B and C stay `NOT_STARTED`. Only when A ends are the waiting ones resolved: the
newest (C) starts and the older (B) becomes `status: "CANCELED"`, `canceled: true`,
`canceledBy: "spinnaker"`, `cancellationReason: "This execution was queued but then canceled
because a newer queued execution superceded it. This pipeline is configured to automatically
cancel waiting executions."` (sic, "superceded"), `startTime: null`, `endTime: null`, stages
still `NOT_STARTED`; Echo sends exactly one `orca:pipeline:failed` event for B.
`F/limit-concurrent/third-trigger-keep-waiting-false/` (`16-c-triggered-b.json`,
`22-after-a-b.json`, `b-echo-events.json`).

**`keepWaitingPipelines: true`.** Nothing is cancelled; waiting executions start one at a time
in trigger order (FIFO: A, then B, then C).
`F/limit-concurrent/third-trigger-keep-waiting-true/`.

**Cancelling a waiting execution.** `PUT /pipelines/{id}/cancel` answers `200` with no body; the
execution becomes `CANCELED` at once with `canceled: true`, `canceledBy: "anonymous"`, the given
`cancellationReason`, `startTime` and `endTime` both `null`, stages `NOT_STARTED`. When the running
one later ends nothing else starts. Echo: two `orca:pipeline:failed` events (status CANCELED).
`F/limit-concurrent/cancel-waiting/`.

**Two pipelines of one application do not interact.** Both ran at the same time; a second
trigger of the first pipeline waited for that pipeline only. The queue is per pipeline config.
`F/limit-concurrent/two-pipelines-same-app/`.

**Absent field.** A plain pipeline saved through Gate without `limitConcurrent` and
`keepWaitingPipelines` is stored without them (Front50 adds no default, `02-stored-config.json`)
and Orca treats it as **`false`**: the second trigger ran concurrently, and the executions carry
`limitConcurrent: false`, `keepWaitingPipelines: false`. `F/limit-concurrent/absent-plain/`.
A **v2 templated** pipeline whose instance config and template `pipeline` section both omit the
fields is treated as **`limitConcurrent: true`, `keepWaitingPipelines: false`**: the second
trigger waited, the executions carry `limitConcurrent: true`.
`F/limit-concurrent/absent-templated/` (and `templated-limit-in-template-only/`, template says
`true`, instance omits it: same result). So in 1.25.4 the default depends on the pipeline kind.

## 2. Declared triggers, notifications, webhook triggers

**Declared but unfired triggers change nothing** in a manually triggered execution: the execution
JSON has the same top-level keys as one without triggers (no `triggers` key at all); the
`trigger` object is the manual one. Declared `notifications` are copied to the execution's
`notifications`. Front50 stores triggers as given (no ids added). Docker and git triggers with
no matching account/igor stay inert. `F/triggers/manual-declared-triggers-and-notifications/`
vs `F/triggers/manual-no-triggers/`.

**`POST /webhooks/webhook/{source}` always answers `200 {"eventProcessed": true, "eventId":
"<uuid>"}`**: for a match, a payload-constraint mismatch, a disabled trigger, an unknown source,
and a match whose required expected artifact is missing. Only the match creates an execution
(the others created none in 60 s). `F/triggers/webhook-*/02-webhook.json`,
`_exchanges.json` (`newExecutions`).

Execution `trigger` of a webhook-started run (`F/triggers/webhook-matching-with-artifacts/
a-final.json`): `type: "webhook"`, `user: "[anonymous]"` (with brackets, unlike manual
`anonymous`), `parameters` from the payload's `parameters`, `artifacts` from the payload's `artifacts` (normalised: `customKind: false`,
`metadata: {}` added), `payload` = the whole POST body, `source`, `enabled`, `payloadConstraints`,
`expectedArtifactIds`, `eventId` (= the response's), `id` (a uuid Echo generates), `preferred:
false`, `notifications: []`, `rebake/dryRun/strategy: false`, and `resolvedExpectedArtifacts` /
`expectedArtifacts` with `boundArtifact` filled. `payloadConstraints` match the payload's
top-level values. With `expectedArtifactIds` set and no matching artifact in the payload, Echo
does not trigger at all (no execution, no Orca call): `F/triggers/webhook-matching-missing-artifact/`.
A trigger without constraints matches any payload: `F/triggers/webhook-no-constraints-embedded-artifact/`.

## 3. Pipeline-level `expectedArtifacts`

- **Bound from a manual trigger's `artifacts`** and consumed by `deployManifest`
  (`source: artifact`, `manifestArtifactId`) plus `requiredArtifactIds` (docker/image bound into
  the Deployment's `image: golden/app`): succeeded; `trigger.artifacts` holds the given artifacts
  (normalised), `trigger.resolvedExpectedArtifacts` / `trigger.expectedArtifacts` the expected
  ones with `boundArtifact`. `F/expected-artifacts/manual-trigger-bound/`
  (`run-objects-golden-art.yaml` shows the bound image).
- **`useDefaultArtifact` + `defaultArtifact`** (embedded/base64): bound to the default, which is
  also appended to `trigger.artifacts`. `F/expected-artifacts/use-default-artifact/`.
- **`usePriorArtifact`**: the second run without artifacts bound the artifacts of the previous
  successful execution, and those prior artifacts also appear in `trigger.artifacts`.
  `F/expected-artifacts/use-prior-artifact/run-1-with-artifacts/`, `.../run-2-without-artifacts/`.
- **Unmatched, no default, no prior**: Gate answers the trigger with **`400`**, body
  `{"timestamp": ..., "status": 400, "error": "Bad Request", "message": "400 "}` (no detail). An
  execution is nevertheless stored: `status: "TERMINAL"`, `canceled: true`,
  `canceledBy: "system"`, `cancellationReason: "Failed on startup: Unmatched expected artifact
  ExpectedArtifact(matchArtifact=Artifact(type=http/file, ..., id=app-missing, boundArtifact=null)
  could not be resolved."`, `startTime`/`endTime` absent, stages `NOT_STARTED`. The message lives
  only in `cancellationReason` (and Orca's log: `InvalidRequestException` from
  `ArtifactResolver.resolveExpectedArtifacts`). `F/expected-artifacts/unmatched-no-default/`
  (`03-trigger-a.json`, `04-executions-of-config.json`, `service-log-excerpt.json`).
- **`bakeManifest` `inputArtifact: {"account": "gitea", "id": "<expected id>"}`** (KUSTOMIZE):
  works with the id bound from a default artifact and from a trigger artifact.
  `F/expected-artifacts/bake-input-artifact-by-id/`, `.../bake-input-artifact-by-id-from-trigger/`.

## 4. `runJobManifest`

Stage fields used: `source: text`, `manifest` (a `batch/v1` Job), `account`/`credentials`,
`application`, `alias: runJob`, `consumeArtifactSource: propertyFile`, `propertyFile: <container
name>`. Tasks: `runJob`, `monitorDeploy`, `promoteOutputs`, `waitOnJobCompletion` (the last one
consumes the property file).

- **Success** (`F/run-job/success-property-file/`): stage SUCCEEDED; context gets `jobStatus`
  (`jobState: "Succeeded"`, `name`, `location`, `pods[]` with Kubernetes pod status,
  `completionDetails` with empty strings), `completionDetails`, `deploy.jobs`,
  `outputs.manifests`, `outputs.createdArtifacts` (type `kubernetes/job`), `artifacts`, and the
  property file. Lines `SPINNAKER_PROPERTY_RELEASE=r-job-1` become `release: "r-job-1"`
  (**key lower-cased**), `SPINNAKER_CONFIG_JSON={...}` is merged as JSON; all go into
  `propertyFileContents` **and** as top-level context keys (`release`, `color`, `nested`,
  `list`). `${#stage('Run job').context.propertyFileContents}` resolves; `${RELEASE}` and
  `context.RELEASE` do not (left unevaluated).
- **Failure** (exit 3, `backoffLimit: 0`; `F/run-job/failure-exit-code/`): stage and execution
  TERMINAL, `waitOnJobCompletion` TERMINAL, `jobStatus.jobState: "Failed"`, no `exception` in
  the context; the exit code is only in `jobStatus.pods[].status.containerStatuses[].state.
  terminated`. The property file is still read (`reason: "boom"`).
- **Cleanup**: Spinnaker does not delete the Job; it stays in the namespace after the run and
  45 s later (`after-45s-objects-golden-job.yaml`). It adds the annotation
  `strategy.spinnaker.io/recreate: "true"`, so a second run with the same `metadata.name`
  replaces the finished Job and succeeds (`F/run-job/same-name-second-run/`).
- **`ttlSecondsAfterFinished: 0`**: Kubernetes deletes the Job before Orca reads it;
  `waitOnJobCompletion` fails with a Clouddriver 404 (`"Job not found (account: target-a,
  location: golden-job, id: job golden-job-ttl)"`) in `context.exception.details` and the stage
  is TERMINAL. `F/run-job/ttl-seconds-after-finished-0/`.
- **`metadata.generateName`** works (name `golden-job-gen-c945k`); the created artifact then has
  no `name`/`reference`. `F/run-job/no-property-file-generate-name/`.

## 5. Stage timeouts (`overrideTimeout: true`, `stageTimeoutMs`)

Every timed-out stage ends `TERMINAL` (execution TERMINAL) with
`context.exception = {"exceptionType": "TimeoutException", "shouldRetry": false, "operation":
"<task name>", "timestamp": ..., "details": {"error": "Unexpected Task Failure", "errors":
["Stage <stage name> timed out after <elapsed>"], "stackTrace": "..."}}`; `<elapsed>` is the
actual elapsed time, humanised ("30 seconds", "49 seconds", "2 minutes"), not the configured
value. The timeout is only checked when a task runs again, so it fires at the first task
execution after the limit:

- `manualJudgment`, 20 s: TERMINAL after 30 s, operation `waitForJudgment` (`F/timeouts/manual-judgment/`).
- `webhook` with `waitForCompletion` polling a status that never matches, 20 s: TERMINAL after
  20 s (`F/timeouts/webhook-wait-for-completion/`).
- `deployManifest` of a Deployment that never becomes ready, 45 s: TERMINAL after 49 s in
  `waitForManifestToStabilize`; later tasks stay NOT_STARTED (`F/timeouts/deploy-manifest-never-ready/`).
- `wait` of 120 s with a 20 s timeout: the wait task is not re-run before its 120 s are up, so
  the stage ran the full 120 s and then ended **TERMINAL** with "timed out after 2 minutes"
  (`F/timeouts/wait/`); with `failPipeline: false, continuePipeline: true` the stage is
  `FAILED_CONTINUE` and the execution SUCCEEDED (`F/timeouts/wait-fail-pipeline-false/`).
- Execution window closed (`restrictExecutionDuringTimeWindow`): a synthetic STAGE_BEFORE stage
  `restrictExecutionDuringTimeWindow` with task `suspendExecutionDuringTimeWindow` is RUNNING (the
  execution RUNNING, not SUSPENDED) until cancelled (`F/timeouts/execution-window-closed/`).

## 6. `deployManifest` of a Rollout with the Rollouts controller running

**The stage does not wait for the canary.** Clouddriver 7.3.3 reports a Rollout as stable as soon
as it is cached (`GET /manifests/target-a/golden-ro/rollout golden-ro` at stage completion:
`status.stable.state: true`, `paused.state: false`, `failed.state: false`, while the controller
says `Paused`). Recorded with `rollout-timeline.json` (Rollout status every 2 s next to the
stage's task statuses):

- **Update with a canary `setWeight: 50` then `pause: {}`** (`F/rollouts-controller/update-canary-pauses/`):
  the controller reached `phase: Paused`, `message: CanaryPauseStep`, `currentStepIndex: 1` about
  6 s in; `waitForManifestToStabilize` ran 2.7 s and the stage SUCCEEDED 14 s after start with
  the Rollout still paused at step 1. "The stage succeeds at canary step 1" is real 1.25.4
  behaviour; nothing promotes the Rollout.
- **Second deploy while paused** (`.../second-deploy-while-paused/`): the controller restarted the
  canary for the new revision (step 0, then `Paused` at step 1 again); the stage SUCCEEDED after
  13 s, again with the Rollout paused.
- **Pods never ready** (`.../never-ready-initial/`, a new Rollout, readiness probe `false`;
  `.../never-ready-update/`, an update of a healthy one): stage SUCCEEDED after about 11 s and 10 s
  while the Rollout stayed `Progressing` with no ready pods.
- **First create** (`.../initial-create/`): SUCCEEDED in 54 s; the Rollout happened to be Healthy
  before `waitForManifestToStabilize` started (the first deploy and the first cache cycles were
  slow), and the stability task did not depend on it.
- Task timeline of every Rollout deploy: `resolveDeploySourceManifest`, `deployManifest`,
  `monitorDeploy` (about 5.5 s), `promoteOutputs`, `waitForManifestToStabilize` (2 to 3 s after
  the first create), `cleanupArtifacts`, `monitorCleanup`, `promoteOutputs`,
  `bindProducedArtifacts`.

## 7. Auth

The stack runs with Fiat and authentication off. `GET /auth/user` answers `200` with
`{"email": "anonymous", "username": "anonymous", "roles": [], "allowedAccounts": [], "enabled":
true, ..., "authorities": []}`, also when `X-SPINNAKER-USER` is sent. A trigger body
`{"type": "manual"}` without `user` yields `trigger.user: "anonymous"` and
`authentication: {"user": "anonymous", "allowedAccounts": []}`. `F/auth/anonymous/`.
Enabling Fiat/x509 was not attempted: it needs a Fiat service, its image (not in the bundle) and
Gate/Orca/Clouddriver security configuration, which is not a small config change.

## Not captured

- `github/file` artifacts: the stack's `ghes` accounts point at a GHES emulator behind a host-side
  recording proxy (session 1, `h_github_artifact.py`); it was not started this session. Only
  `http/file`, `embedded/base64`, `docker/image` and `git/repo` were used.
- Fiat/x509 authentication (above).
- Webhook triggers on a `limitConcurrent` pipeline, and Echo's behaviour for the declared email
  notification (Echo has no mail configuration; no request reached the sink beyond the usual
  events).
- Numbers are from amd64 images under emulation; absolute durations are slower than on native
  hardware. The orderings and shapes are what to rely on.
