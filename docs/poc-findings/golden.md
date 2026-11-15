# PoC finding: golden capture of real Spinnaker 1.25.4

M0 item 8. A real Spinnaker 1.25.4 was run once in Kind (Podman, arm64 Mac, amd64 images under
QEMU) and driven with pipelines shaped like the placeholder template. Recordings:
`fixtures/spinnaker/1.25.4/` (index and slimming rules in its `README.md`; 438 files, 14.5 MB
committed, raw 335 MB kept gzip-compressed in `pocs/golden/out/raw/`). Scripts: `pocs/golden/`
(`run.sh` runs everything; `README.md` has the step-by-step bring-up). Captured 2026-11-12/13.

## Versions and what ran

| Service | Version | Notes |
|---|---|---|
| Gate | 1.21.0-20210215200018 | BOM 1.25.4 |
| Orca | 2.19.0-20210209140018 | BOM 1.25.4 |
| Clouddriver | 7.3.3-20210322155326 | BOM 1.25.4; bundled kubectl v1.18.10 (linux/amd64), Java 11.0.9 |
| Front50 | 0.26.2-20210216140019 | BOM 1.25.4; S3 storage on MinIO |
| Echo | **2.15.0-20201009170017** | BOM 1.25.4 says 2.16.0-20210208200018 (commit 6b1f6d6); not obtainable, see below |
| Redis 7.2.7, MinIO RELEASE.2024-10-29, Gitea 1.26.4 | | Kubernetes 1.31.14 (Kind 0.31.0) |

Image IDs: `fixtures/.../versions/pods-image-ids.json` (e.g. orca config digest
`sha256:13efa858…`); effective config: `versions/spinnaker-config.yaml`, `spinnaker-deployments.yaml`.
Rosco was not run (no bake stages). Deck, Fiat, Igor, Kayenta, Halyard absent.

**Images are gone upstream.** Every pre-2024 tag has been pruned from
`us-docker.pkg.dev/spinnaker-community/docker` (tag list checked: no 1.2x-era tags remain), and
`gcr.io/spinnaker-marketplace` stops at about Spinnaker 1.24 (Echo up to 2.15.1). Gate, Orca,
Clouddriver and Front50 came from the old harness's bundle cache
(a local archive made 2026-07-24 from the
original registry; each archive's SHA-256 matched its bundle manifest). For Echo the closest
official image is 2.15.0-20201009170017 (Spinnaker 1.23.x, `gcr.io/spinnaker-marketplace`). The
GitHub compare 2.15.0→2.16.0 shows no change in `echo-rest` or the event model; differences are in
notifications, pipeline triggers, pubsub, scheduler, and kork 7.78.0→7.99.1. Treat Echo-side
behaviour (REST wrapping, retries) as 2.15.0. Event *content* is produced by Orca 2.19.0 (exact).
`docker.io/minio/minio` also no longer pulls (`insufficient_scope`); the bundle's arm64 archive
was loaded. **Keep the bundle cache and `pocs/golden/out/images/`**: without them the capture
cannot be reproduced.

## Configuration that worked (property names)

- Pipeline templates v2: no switch needed at these versions. Orca gates
  `PipelineTemplateConfiguration` and `V2PipelineTemplateController` on
  `${pipeline-templates.enabled:true}` (orca-pipelinetemplate `.../config/PipelineTemplateConfiguration.java`,
  orca-web `V2PipelineTemplateController.java`); set anyway as Halyard does
  (`OrcaProfileFactory`: `pipelineTemplates.enabled`, `pipelineTemplate.enabled`). Front50's
  `/v2/pipelineTemplates` is unconditional and needs a `PipelineTemplateDAO` (present with S3
  storage; `CommonStorageServiceDAOConfig`). Gate's `V2PipelineTemplatesController` is
  unconditional. Halyard's other effect is Deck-only (`features.pipelineTemplates`).
- Template names must match `^[a-zA-z0-9-&\s]+$` (`SaveV2PipelineTemplateTask.validate`): a colon
  fails the create task (TERMINAL) with Gate still answering 200.
- Echo: Orca `echo.enabled: true`, `echo.baseUrl` (orca-echo `EchoConfiguration`,
  `@Value('${echo.base-url}')`). Echo `rest.enabled: true`, `rest.endpoints[]` with `url`, `wrap`,
  `flatten`, `retryCount` (echo-rest `RestProperties`; also `eventName`, `fieldName`, `template`,
  `headers`, `insecure`). Echo also needs `services.fiat.baseUrl` even with Fiat disabled (NPE at
  start otherwise), `services.front50/orca.baseUrl`, `scheduler.enabled: false`. Four endpoints
  were configured at once: plain, `wrap: true`, `flatten: true`, and `toggle` (`retryCount: 3`,
  used for receiver-failure tests). Gate `services.echo.enabled/baseUrl` is needed only for
  `POST /pipelines/v2/{app}/{name}`.
- Clouddriver accounts `target-a`, `target-b` (same in-cluster kubeconfig). `kinds`: namespace,
  pod, replicaSet, service, configMap, secret, deployment, Rollout.argoproj.io,
  VirtualService.networking.istio.io. GitHub artifact accounts `ghes` and `ghes-raw`
  (`useContentAPI: true`) under `artifacts.github`.
- Memory (limits after OOM kills during the capture): Clouddriver 2560Mi (OOM at 1536Mi and
  2Gi; each deploy runs kubectl under QEMU in the container), Orca 1280Mi (OOM at 896Mi once Echo
  is on), Echo 1280Mi (OOM at 704Mi), Front50 1Gi (OOM at 768Mi after ~50 min), Gate 768Mi
  (restarted once, late). Node peak about 6.6 GB of the 10 GB VM. The VM disk filled to 100%
  while loading images: containerd keeps both layer blobs and snapshots; `stack.py` deletes the
  blobs afterwards.

## Behaviour for the emulator

**Gate API (`gate-api/`).** Template create/update/delete are Orca tasks: Gate returns **200
with the task JSON** whatever happens; failure shows only as `status: TERMINAL` plus a
`variables[key=exception]` entry (duplicate id: Front50 400 inside; missing id: NPE). Wrong schema
→ 500 `"Pipeline template schema version is invalid"`; malformed JSON → 400 empty body; unknown
template GET → 404 wrapping Front50's body. `GET /v2/pipelineTemplates?scopes=global` → 500
(ClassCastException, a Gate bug). Tags work (`?tag=stable`); `/versions` groups by id.
`POST /v2/pipelineTemplates/plan` returns the planned pipeline: **`templateVariables` are
substituted at plan time, runtime expressions (`parameters`, `execution`, `trigger`) stay as
strings** and are listed in an `expressionEvaluationSummary` at INFO level; missing variable →
400 wrapping Orca's `"Missing variable values for: manifestRef"`; unknown template → 400
`"retrofit.RetrofitError: 404"`. Saving a pipeline: `POST /pipelines` → 200 empty body after the
save task (2.5 s); the config was visible 0.7 s later. The stored config keeps `schema`,
`template.reference`, `variables`, `stages: []` (never the expanded stages). An application does
not have to exist (save for `refapp-noapp` succeeded; `GET /applications/refapp-noapp` 404).
Re-saving an existing name without its `id` → 400 `"A pipeline with name … already exists"`
(`gate-api/70`, `71`). Unknown template on save → 400 `"null"`; missing variable saves fine and
fails at trigger (400 `"400 "`). Trigger by name or id → **202 `{"ref": "/pipelines/<ulid>"}`**;
v2 trigger → 202 `{eventId, ref}`; unknown pipeline/application → 404 `"Pipeline configuration not
found (id: …)"`. Gate's required-parameter check uses the saved config's `parameterConfig`, which
is empty for templated pipelines, so a missing required parameter is not rejected (202); the
direct trigger also does **not** apply the template's parameter defaults (`requester` missing →
expression left unevaluated) while the v2 (Echo) trigger does. Cancel → 200 empty, also for a
finished execution; unknown id → 404. `/applications` lists Clouddriver-derived applications
from cluster monikers (e.g. `golden` from the sink's name) before any Front50 application exists.

**Execution JSON and status sequence (`reference/`).** Execution `RUNNING` with all stages
`NOT_STARTED` at the first poll, then stage `RUNNING`, tasks walk `NOT_STARTED → RUNNING →
SUCCEEDED`, execution `SUCCEEDED` about 0.5 s after the last stage (reference run 31 s). The
deployManifest task list is resolveDeploySourceManifest, deployManifest, monitorDeploy,
promoteOutputs, waitForManifestToStabilize, cleanupArtifacts, monitorCleanup, promoteOutputs,
bindProducedArtifacts. A failed parallel branch makes the execution `TERMINAL` while the sibling
is still `RUNNING`, then `CANCELED` (`gate-api/exec-by-name`, `failures/deploy-namespace-missing`).
Numbers from Kubernetes come back as floats (`"generation": 1.0`). Two accounts deploying the
same objects into one namespace in parallel race (`AlreadyExists`, seen in an early run); the
template therefore gives account B `namespaceOverride: <namespace>-b`.

**deployManifest side effects (`*-objects-*.yaml`).** Every object gets labels
`app.kubernetes.io/managed-by: spinnaker` and `app.kubernetes.io/name: <moniker app>` (only if
absent), annotations `artifact.spinnaker.io/{location,name,type,version}`,
`moniker.spinnaker.io/{application,cluster}` (cluster = `<kind> <name>`), and kubectl's
`last-applied-configuration`; pod templates get the same. Context outputs:
`outputs.manifests` (live objects), `outputs.createdArtifacts` (`kubernetes/<kind>`, `location`,
`metadata.account`), `outputs.manifestNamesByNamespace`, `stableManifests`, `kato.tasks`.
**ConfigMap/Secret versioning** (`variants/configmap-versioning/`): names get `-v000`, label
`moniker.spinnaker.io/sequence: "0"`, annotation `artifact.spinnaker.io/version: v000`; references
in the Deployment (`configMapKeyRef`, `secretKeyRef`, `envFrom`, volumes) are rewritten; an
unchanged redeploy reuses `v000`; a changed one creates `v001` and leaves `v000`.
`strategy.spinnaker.io/versioned: "false"` keeps the plain name. `namespaceOverride` replaces the
manifest namespace everywhere including `artifact.spinnaker.io/location`.

**Webhook stage.** Request: POST, `Accept: application/json, application/cbor,
application/*+json, text/plain, */*`, custom headers, `Content-Type: application/json`,
`User-Agent: okhttp/3.14.9`, compact JSON body with evaluated payload. Context `webhook`:
`{headers, statusCodeValue, body (parsed JSON), statusCode: "OK"}`. 2xx succeeds; **4xx fails at
once**; **5xx and unknown host are retried every ~10 s until the task's 5-minute timeout**, then
`TERMINAL` with `TimeoutException`; connection refused and a dropped connection fail at once;
the read timeout is about **20 s** (`slow/10` succeeds, `slow/20` and `slow/150` fail with
`timeout`). Failure policies: default → `TERMINAL`; `failPipeline: false` → stage `STOPPED`,
execution `SUCCEEDED`, downstream not run; `continuePipeline: true` → `FAILED_CONTINUE`,
downstream runs; `completeOtherBranchesThenFail` → `STOPPED`, siblings finish, execution
`TERMINAL`. `stageEnabled` false → `SKIPPED`, downstream runs. Cancel → execution `CANCELED`,
`canceled: true`, `canceledBy`, `cancellationReason`; a blocked synchronous webhook stays
`RUNNING`.

**Deploy failures.** Invalid manifest: kubectl validation text in `kato.tasks[].exception`;
kind outside `kinds`: Clouddriver 400 `"…Kind [serviceAccount] missing in 'kinds' of kubernetes
account configuration"`; unknown account 400 `"credentials not found"`; artifact 404 retried for
~100 s then `"Unable to download the contents of artifact …"`. `github/file`
(`github-artifact/`): with `useContentAPI` Clouddriver sends one GET to the contents URL with
`?ref=<version>`, `Accept: application/vnd.github.v3.raw`, `Authorization: token …`,
`User-Agent: okhttp/2.7.5`; without it, a metadata GET then a GET of `download_url`. Both deployed
from Mockyard's GHES emulator.

**Expressions (`expressions/corpus.json`, 177 entries).** Whole-string expressions keep their
type (int, float, boolean, map, list); `${7 / 2}` → 3, `${2147483647 + 1}` overflows to
-2147483648. Mixed strings render lists as `1,2`, booleans `true`, floats `2.5`; **a map or `null`
inside a mixed string fails** and the string is left unchanged. Failed expressions leave the
original text in place and add `expressionEvaluationSummary` entries keyed by the expression
without delimiters (`"value is null"`, helpers rewritten as `#stage( #root.execution, 'x')`);
missing properties are INFO, real errors ERROR. Notable: `${null}`, `${parameters.missing}`,
`${trigger.missing?.x}`, `${1/0}`, string>int comparison and `execution.type` all fail;
`${#toInt('abc')}` fails; `T(java.lang.Math)` and `new java.lang.String` work, `T(Runtime)` and
`new ArrayList` do not; **assignment `${parameters.x = 'changed'}` mutates the parameter for all
later stages** (the typed webhook received `"changed"`). `#judgment` of a missing or non-manual
stage fails. evaluateVariables outputs become top-level variables downstream with types kept.
`failOnFailedExpressions: true` makes the stage `TERMINAL` with `exception.details.errors`; without
it the stage proceeds with the raw string (a webhook URL with a failed expression then fails).
`skipExpressionEvaluation: true` **had no visible effect** at this version: artifact and text
manifests were evaluated the same as with `false` (`variants/skip-expression-evaluation*`;
`ManifestEvaluator` honours the flag, but the stage context is evaluated again by later tasks).
An int-producing expression in ConfigMap data broke the deploy (`cannot unmarshal number`).
Template variables of type int/object/list keep their types at runtime.

**Echo events (`echo/`, every `*-echo-events.json`).** Types: `orca:pipeline:{starting,complete,
failed}`, `orca:stage:{…}`, `orca:task:{…}`; a 1-stage pipeline emits 6 events, the reference
run 46 per endpoint. Plain body `{details:{source:"orca", type, created (string ms), application,
requestHeaders:{}}, content:{execution, executionId, …}, eventId}`; stage/task events add
`name`, `stageId`, `context`, `isSynthetic`, `taskName` (`"deployManifest.monitorDeploy"`).
`wrap` → `{eventName:"spinnaker_events", payload:<plain>}`; `flatten` → `details` and `content`
are JSON strings. Echo POSTs to `<url>/` (trailing slash added), `Content-Type:
application/json; charset=UTF-8`, `User-Agent: okhttp/3.14.9`. Arrival order is not emission order
(stage:starting can arrive before pipeline:starting); cancel produced `orca:pipeline:failed`
twice. Receiver failure: `retryCount: 3` → exactly 3 attempts 200 ms apart for HTTP 500; a dropped
connection gets extra OkHttp retries (up to 7); then the event is dropped (no queue).

## Not captured, or with caveats

- Exact Echo 2.16.0 (see above). The A-scenario executions (`gate-api/exec-*`) used the
  template after `namespaceOverride` was added but before A created namespace `golden-ref-b`, so
  their deploy B failed; successful equivalents are in `reference/` and `variants/`. A was not
  re-run because the stand-in tests already consume those files.
- During D an orphaned copy of `d_failures.py` ran in parallel for about 30 min, so some sink
  windows contain other executions' requests; the committed webhook files are filtered to each
  case's own path (raw kept), Echo files were always filtered by execution id.
- Polling: only the reference run has full response bodies at every status change
  (`reference/run1-snapshots/`); other scenarios have per-poll status summaries and the final body.
- No Rollout/Istio controllers: Rollout and VirtualService were generic CRDs (stable at once).
- `#fromUrl` against the sink returned pretty JSON text (sink formatting, not Spinnaker).

## Recommendation

Use these fixtures as the M6 oracle: plan-time substitution of `templateVariables` only, the
leave-on-failure expression semantics with summary keys as recorded, the webhook retry/timeout
table above, and the deployManifest annotation/versioning rules. Record in `FIDELITY.md` that
Echo is 2.15.0. Keep `pocs/golden/out/` and the old bundle cache until a corporate mirror holds
the 1.25.4 images.

## Session 2 (2026-11-13): stage types used by the owner's templates

Same stack plus **Rosco 0.24.0-20210210110018** (bundled kustomize v3.8.5; image from the same
checksum-verified bundle cache). Orca's Rosco calls and Rosco's Clouddriver calls went through two
recording reverse proxies (`golden/rosco-proxy`, `golden/clouddriver-proxy`; `sink.py` with
`UPSTREAM` set), so the exact bake and artifact-fetch requests are in `rosco-*requests.json`.
Recordings: `fixtures/.../stages/<stage-type>/<case>/` (52 cases, 523 files) and
`expressions-stages/corpus.json` (124 entries: 69 evaluateVariables, 55 expression
preconditions). Scripts: `j_preconditions.py`, `k_wait_judgment.py`, `m_manifests.py`,
`p_bake.py`, `q_child_pipeline.py`, `r_composite.py`, `s_expressions2.py` (shared helpers in
`cases.py`). Session-1 files were not touched (SHA-256 of all 438 verified before and after);
`slim.py --only stages/ expressions-stages/` applies the extra session-2 rules (plain Echo endpoint
only, no per-stage list in the Echo execution summary, summarised duplicate execution lists).
Committed size went from 14.6 MB to 22.3 MB.

No Clouddriver account or kinds change was needed: `pod`, `deployment`, `configMap`, `service`
were already allowed; findArtifactsFromResource, patchManifest and deleteManifest worked against
them, and a Pod manifest deployed fine. Rosco needed only `services.clouddriver.baseUrl` and the
existing `artifacts.git-repo` account `gitea`.

### checkPreconditions (`stages/check-preconditions/`, 20 cases)

- **Synthetic stages.** For each entry of `preconditions` Orca adds one `STAGE_BEFORE` child
  stage, `type: checkPreconditions`, name `"Check precondition (<type>)"` (all identical, e.g.
  three "Check precondition (expression)"), `refId` `"<parent>< n"` (`1<1`, `1<2`, …),
  `parentStageId` = parent id, `syntheticStageOwner: "STAGE_BEFORE"`, one task `checkPrecondition`.
  Its context is the parent context without `preconditions`, merged with the precondition
  (`preconditionType`, `type: checkPreconditions`, `failPipeline` if given, `context`). The parent
  keeps `preconditions` exactly as sent and has no tasks; its status follows the children.
  Echo shows stage/task events for the children too.
- **Expression evaluation.** `ExpressionPreconditionTask` wraps the text as `${<expression>}`,
  evaluates it, and passes only if `Boolean.valueOf(result)` is true (case-insensitive "true").
  It stores the result as a **string** in `context.context.expressionResult`. Recorded results:
  `true`, `'true'`, `'TRUE'`, `#toBoolean('true')` and comparisons that are true pass; `'yes'`,
  `1`, `0`, maps (`{a=1}`), lists (`[true]`), `false` and `'false'` fail. `null`, undefined names,
  syntax errors and an empty expression fail and add `exception.details.errors` ("Failed Expression
  Evaluation"). A missing parameter in a comparison (`parameters.nope == 'x'`) is just false. With
  no `expression` key the default `"false"` fails. **Given with `${…}`**, the stage-start
  evaluation has already replaced the text, so `context.expression` is stored as a JSON
  boolean (`true`/`false`) and the task then evaluates `${true}`. Helper calls are stored rewritten
  (`#stage( #root.execution, 'X')`).
- **Failure shape.** A plain false expression produces **no `exception` at all**:
  `failureMessage` stays in the context but nothing else carries an error. Default and
  `failPipeline: true` → child and parent `TERMINAL`, execution `TERMINAL`, downstream
  `NOT_STARTED`, parallel siblings `CANCELED`. `failPipeline: false` → `STOPPED`, execution
  `SUCCEEDED`, downstream not run. `continuePipeline: true` (in the precondition or on the parent
  stage) → `FAILED_CONTINUE`, downstream runs. `completeOtherBranchesThenFail` in the precondition
  → `STOPPED` and execution `TERMINAL` after the siblings finish; on the parent stage it made the
  child `TERMINAL`, the parent `STOPPED`, the execution `TERMINAL`. With several preconditions,
  one false makes the parent fail while the others succeed. `stageEnabled` false → parent `SKIPPED`,
  no children created.
- Contexts work: parameters, trigger, execution, `#stage('…').status`, another stage's
  webhook result. In a v2 template (`template-gated-*`), `${ templateVariables.gateExpression }`
  is substituted at plan time into the expression text, and a check after the deploys
  (`#stage('Deploy to account A').status.toString() == '…'`) verified them.
- `stageStatus`: mismatch → `PreconditionFailureException` "The status of stage Wait first was
  asserted to be TERMINAL, but was actually SUCCEEDED"; unknown stage → `ConfigurationException`
  "Failed to find stage … Please specify a valid stage name". `clusterSize` against a Kubernetes
  account: "Unable to determine application for cluster deployment golden-web" (cluster name
  without moniker), and with `moniker.app` "expected >= 1 server groups in golden-pre but found 0"
  (a Deployment is not a server group for it).

### Other stage types

- **wait** (`stages/wait/`): `waitTime` from an expression works as an int or string ("2");
  missing `waitTime` and 0 finish at once. Skipping: `PATCH /pipelines/{id}/stages/{stageId}`
  `{"skipRemainingWait": true}` (200, returns the execution); the stage then has
  `skipRemainingWait: true`, `lastModifiedBy: "anonymous"`, `lastModified{user, allowedAccounts,
  lastModifiedTime}`.
- **manualJudgment** (`stages/manual-judgment/`): while waiting, the stage is `RUNNING` with task
  `waitForJudgment` `RUNNING`, and Echo has only stage/task starting events (no judgment-specific
  REST event). The same PATCH with `{"judgmentStatus": "continue"|"stop", "judgmentInput": "…"}`
  answers it; `lastModifiedBy` is `"anonymous"` even with an `X-SPINNAKER-USER` header (no auth).
  Continue → `SUCCEEDED`; stop → `TERMINAL` (execution `TERMINAL`); stop with `failPipeline: false`
  → `STOPPED`, execution `SUCCEEDED`, downstream not run. `#judgment('…')`/`#judgement` return
  the input; without `judgmentInputs` the call fails ("doesn't contain judgmentInput"). Cancel
  while waiting → stage and execution `CANCELED`. `propagateAuthenticationContext` is kept as given.
- **findArtifactsFromResource** (`stages/find-artifacts-from-resource/`): outputs `artifacts` and
  `manifest`; for a Deployment the artifacts are its `docker/image` and the referenced
  `kubernetes/configMap` (versioned name `golden-cfg-v000`); a ConfigMap yields `[]`; dynamic mode
  adds `manifestName`. A later stage used the image reference through `#stage(...)`. Missing
  resource → Clouddriver 404 "Manifest (account: …, location: …, name: …) not found".
- **patchManifest** (`stages/patch-manifest/`): `patchBody` as a list (one map for
  strategic/merge, the op list for json) or a single map; source text or artifact. With `record:
  true` the object gets `kubernetes.io/change-cause: kubectl patch … --record=true --type=…
  --patch=…`; `record: false` leaves the previous cause. Outputs include `allArtifacts`,
  `outputs.manifests`, `outputs.manifestNamesByNamespace`. Missing object → kubectl "NotFound"
  text in `kato.tasks[].exception`; bad json path → "Patch failed: The request is invalid".
- **deleteManifest** (`stages/delete-manifest/`): static (`manifestName`), label selectors
  (`mode: label`, `kinds`, `labelSelectors.selectors[]`) and dynamic (`cluster`, `criteria`) all
  worked; deleting an absent object **succeeds**. Before/after objects are in `before-objects-*`
  and `run-objects-*`.
- **bakeManifest KUSTOMIZE** (`stages/bake-manifest/`): Orca → Rosco `POST
  /api/v2/manifest/bake/KUSTOMIZE` body `{templateRenderer, outputName, outputArtifactName,
  inputArtifact (git/repo), kustomizeFilePath}` (`overrides` not sent); Rosco → Clouddriver `PUT
  /artifacts/fetch/` with the git/repo artifact (tarball response). Rosco returns an
  `embedded/base64` artifact; the stage outputs it under `artifacts` and the following deploy
  consumed it by `manifestArtifactId`. Broken or missing kustomization → Rosco 500 with the
  kustomize error inside a `RetrofitError` exception. **Orca gives up after ~20 s**
  (`overlay-first-bake-timeout`: a strategic-merge overlay took 21–37 s under QEMU and the stage
  failed with `NETWORK timeout` while Rosco later answered 200).
- **pipeline** (`stages/pipeline/`): the child trigger is `type: "pipeline"`, `user: "anonymous"`,
  `parameters` from `pipelineParameters` (expressions evaluated), the full `parentExecution`
  and `parentPipelineStageId`. The parent stage context gets `executionId`, `executionName`,
  and `status` (when waiting); child outputs appear as the stage's outputs. Child failure →
  parent stage `TERMINAL`/`STOPPED`/`FAILED_CONTINUE` per `failPipeline`/`continuePipeline`, with
  `exception.source{executionId, stageIndex, stageName, stageId}` pointing at the failed child
  stage. `waitForCompletion: false` → stage `SUCCEEDED` at once without `status`. Cancelling the
  parent cancelled the child.
- **Composite v2 template** (`stages/composite/`): precondition → bake → two deploys → find → patch
  → webhook → wait → child pipeline → delete, success in 85 s; the webhook payload received
  the found image, the patch's `manifestNamesByNamespace` and the baked artifact type. The
  failure run stops at the webhook (404) with the later stages `NOT_STARTED`.
- **Expressions** (`expressions-stages/corpus.json`, plus `stages/expressions/stage-helpers`):
  `#manifestLabelValue` failed for every argument form ("A valid Deploy Manifest stage name is
  required"), `#deployedServerGroups()` is `[]` after deployManifest, `#triggerResolvedArtifact*`
  fail without trigger artifacts, `#cfServiceKey` returns `{}`; Kubernetes numbers are floats
  (`generation` 1.0).

### Not produced

- Bake of the strategic-merge overlay within Orca's timeout (recorded as the timeout case
  instead; the successful overlay omits the patch).
- `#manifestLabelValue` returning a value (it never did against deployManifest at this version).
- A `clusterSize` precondition that passes (it does not count Kubernetes Deployments here).
