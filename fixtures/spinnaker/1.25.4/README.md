# Spinnaker 1.25.4 golden capture

Recorded once from a real Spinnaker 1.25.4 (Gate, Orca, Clouddriver, Front50, Echo, Redis, MinIO) in Kind
under Podman on arm64 (amd64 images under emulation). Produced by the scripts in `pocs/golden/`; the
write-up is `docs/poc-findings/golden.md`. Files are raw recordings unless marked *Derived*.
No recording was hand-edited. IDs, timestamps and IPs are as recorded (not normalised).

## Raw recordings and slimming

The complete raw recordings (about 335 MB, mostly Echo events that embed the full execution)
are kept outside git, gzip-compressed, at `pocs/golden/out/raw/<same path>.gz` on the capture
machine. This committed set is regenerated from them by `uv run python pocs/golden/slim.py`
(rules in its docstring and in each slimmed file's `_note`):

- Echo event files keep every request in arrival order with headers and full `details`;
  `bodyText` becomes `bodyTextLength`/`bodyTextSha256`; `content.execution` becomes a summary
  (id, status, trigger parameters, per-stage id/refId/name/type/status/start/end) plus
  `executionSha256`; stage/task `content.context` over 1 KiB becomes its keys plus `contextSha256`.
- `echo/examples/<plain|wrap|flatten>/<type>.json`: one complete unmodified request per event
  type and endpoint configuration (smallest in the reference run and `failures/webhook-500-default`).
- `*-polling.json`: first, last and every status-changing poll, with `pollIndex`.
- `failures/*/run-webhook-requests.json`: only the case's own webhook path(s); other executions
  that were still retrying in the same window are dropped.

Session 2 (`stages/`, `expressions-stages/`) was slimmed with `slim.py --only stages/
expressions-stages/`, which leaves the first session's files untouched. Extra session-2 rules:
Echo files keep only `/echo/plain/` deliveries (other endpoints are transforms recorded in
session 1) and the execution summary has `stageCount` + `stagesSha256` instead of the stage list;
`stages/pipeline/*/NN-executions-list.json` keep per-execution summaries except
`child-success-wait` (complete).

Session 4 (`features/artifact-expressions/`) was recorded on native amd64 in plain containers
(`pocs/golden/docker_stack.py`): the same service images (from ghcr.io/aluminous/cloud-backports)
and configuration, RustFS instead of MinIO, and no cluster behind the two Kubernetes accounts.

To regenerate the raw recordings, re-run the capture (`pocs/golden/run.sh`, see
`pocs/golden/README.md`); new runs differ in ids and timestamps.

## Service versions

| Service | Version (BOM 1.25.4) | Image |
|---|---|---|
| Gate | 1.21.0-20210215200018 | us-docker.pkg.dev/spinnaker-community/docker/gate:1.21.0-20210215200018 |
| Orca | 2.19.0-20210209140018 | us-docker.pkg.dev/spinnaker-community/docker/orca:2.19.0-20210209140018 |
| Clouddriver | 7.3.3-20210322155326 | us-docker.pkg.dev/spinnaker-community/docker/clouddriver:7.3.3-20210322155326 |
| Front50 | 0.26.2-20210216140019 | us-docker.pkg.dev/spinnaker-community/docker/front50:0.26.2-20210216140019 |
| Echo | **2.15.0-20201009170017** (BOM says 2.16.0-20210208200018; image no longer published, see write-up) | gcr.io/spinnaker-marketplace/echo:2.15.0-20201009170017 |
| Rosco (session 2 only) | 0.24.0-20210210110018 | us-docker.pkg.dev/spinnaker-community/docker/rosco:0.24.0-20210210110018 (bundled kustomize v3.8.5) |


Running image IDs are in `versions/pods-image-ids.json`; configuration in `versions/spinnaker-config.yaml`.
Session 2 (Rosco on, Orca's Rosco and Rosco's Clouddriver calls through recording proxies): `stages/versions/`.

## E. `echo/` (46 files)

Produced by `pocs/golden/e_echo.py`. Echo REST delivery when the receiver fails; per-endpoint event summaries.

- `01-baseline-trigger.json`: Gate exchange `baseline-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `02-toggle-500-trigger.json`: Gate exchange `toggle-500-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-toggle-drop-trigger.json`: Gate exchange `toggle-drop-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `baseline-echo-log-excerpt.json`: Echo log lines about failed deliveries during `baseline`
- `baseline-echo-requests.json`: Slimmed Echo REST deliveries in the `baseline` window
- `baseline-final.json`: Raw GET /pipelines/{id} body at completion for `baseline`
- `baseline-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `baseline`

### `echo/examples/flatten/`

- `orca_pipeline_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_starting.json`: Complete unmodified Echo delivery example for this event type

### `echo/examples/plain/`

- `orca_pipeline_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_starting.json`: Complete unmodified Echo delivery example for this event type

### `echo/examples/wrap/`

- `orca_pipeline_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_pipeline_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_stage_starting.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_complete.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_failed.json`: Complete unmodified Echo delivery example for this event type
- `orca_task_starting.json`: Complete unmodified Echo delivery example for this event type
- `summary-failures__cancel-mid-run__run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `summary-failures__cancel-mid-run__run`, arrival order
- `summary-failures__webhook-500-default__run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `summary-failures__webhook-500-default__run`, arrival order
- `summary-reference__run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `summary-reference__run1`, arrival order
- `toggle-500-echo-log-excerpt.json`: Echo log lines about failed deliveries during `toggle-500`
- `toggle-500-echo-requests.json`: Slimmed Echo REST deliveries in the `toggle-500` window
- `toggle-500-final.json`: Raw GET /pipelines/{id} body at completion for `toggle-500`
- `toggle-500-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `toggle-500`
- `toggle-drop-echo-log-excerpt.json`: Echo log lines about failed deliveries during `toggle-drop`
- `toggle-drop-echo-requests.json`: Slimmed Echo REST deliveries in the `toggle-drop` window
- `toggle-drop-final.json`: Raw GET /pipelines/{id} body at completion for `toggle-drop`
- `toggle-drop-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `toggle-drop`

## F. `expressions/` (29 files)

Produced by `pocs/golden/f_expressions.py`. SpEL expression corpus (corpus.json) and the executions it came from.

- `01-save-corpus.json`: Gate exchange `save-corpus`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger-corpus.json`: Gate exchange `trigger-corpus`: request (method, path, headers, body) and response (status, headers, body)
- `03-save-expr-fail-on-failed.json`: Gate exchange `save-expr-fail-on-failed`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-expr-fail-on-failed.json`: Gate exchange `trigger-expr-fail-on-failed`: request (method, path, headers, body) and response (status, headers, body)
- `05-save-expr-lenient-fields.json`: Gate exchange `save-expr-lenient-fields`: request (method, path, headers, body) and response (status, headers, body)
- `06-trigger-expr-lenient-fields.json`: Gate exchange `trigger-expr-lenient-fields`: request (method, path, headers, body) and response (status, headers, body)
- `07-plan-expr-template.json`: Gate exchange `plan-expr-template`: request (method, path, headers, body) and response (status, headers, body)
- `08-save-expr-template.json`: Gate exchange `save-expr-template`: request (method, path, headers, body) and response (status, headers, body)
- `09-trigger-expr-template.json`: Gate exchange `trigger-expr-template`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `corpus-final.json`: Raw GET /pipelines/{id} body at completion for `corpus`
- `corpus-gate-evaluateExpression.json`: Gate /pipelines/{id}/evaluateExpression result for each corpus expression
- `corpus-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `corpus`
- `corpus-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `corpus`
- `corpus.json`: Machine-readable expression corpus (expression, context, output, JSON type, errors)
- `expr-fail-on-failed-final.json`: Raw GET /pipelines/{id} body at completion for `expr-fail-on-failed`
- `expr-fail-on-failed-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `expr-fail-on-failed`
- `expr-fail-on-failed-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `expr-fail-on-failed`
- `expr-lenient-fields-final.json`: Raw GET /pipelines/{id} body at completion for `expr-lenient-fields`
- `expr-lenient-fields-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `expr-lenient-fields`
- `expr-lenient-fields-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `expr-lenient-fields`
- `expr-template-final.json`: Raw GET /pipelines/{id} body at completion for `expr-template`
- `expr-template-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `expr-template`
- `expr-template-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `expr-template`
- `pipeline-corpus.json`: Input sent to Spinnaker: `pipeline-corpus`
- `pipeline-expr-fail-on-failed.json`: Input sent to Spinnaker: `pipeline-expr-fail-on-failed`
- `pipeline-expr-lenient-fields.json`: Input sent to Spinnaker: `pipeline-expr-lenient-fields`
- `pipeline-expr-template.json`: Input sent to Spinnaker: `pipeline-expr-template`
- `template-expr.json`: Input sent to Spinnaker: `template-expr`

## S2-F. `expressions-stages/` (1 files)

Produced by `pocs/golden/s_expressions2.py`. Second expression corpus built from the session-2 executions.

- `corpus.json`: Machine-readable expression corpus (expression, context, output, JSON type, errors)

## D. `failures/` (159 files)

Produced by `pocs/golden/d_failures.py`. Webhook and deploy failure modes, failure policies, stageEnabled, cancel.


### `failures/cancel-mid-run/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-cancel.json`: Gate exchange `cancel`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/deploy-artifact-404/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/deploy-invalid-manifest/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/deploy-kind-not-allowed/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/deploy-namespace-missing/`

- `01-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `failures/deploy-unknown-account/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/stage-disabled-expression/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-404-continue/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-404-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-500-complete-other-branches/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-500-continue/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-500-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-500-halt-branch/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-500-parallel-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-connection-refused/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-drop-connection/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-slow-10s/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-slow-150s/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-slow-20s/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `failures/webhook-unknown-host/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

## S3. `features/` (832 files)

Produced by `pocs/golden/t_concurrency.py, u_triggers.py, v_artifacts.py, w_run_job.py, x_timeouts.py, y_rollouts.py, z_auth.py (session 3; helpers in features.py), za_artifact_expressions.py (session 4: artifact-expressions/)`. Session 3: limitConcurrent/keepWaitingPipelines queueing, declared and webhook triggers, pipeline expectedArtifacts, runJobManifest, stage timeouts and an execution window, deployManifest of a Rollout with the Argo Rollouts controller running, anonymous auth. Findings: docs/poc-findings/golden-capture-3.md. Not enumerated by the conformance tests.


### `features/artifact-expressions/default-artifact/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-c.json`: Gate exchange `trigger-c`: request (method, path, headers, body) and response (status, headers, body)
- `05-trigger-d.json`: Gate exchange `trigger-d`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/default-artifact/a-snapshots/`


### `features/artifact-expressions/default-artifact/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/artifact-expressions/default-artifact/b-snapshots/`


### `features/artifact-expressions/default-artifact/`

- `c-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `c`, arrival order
- `c-final.json`: Raw GET /pipelines/{id} body at completion for `c`
- `c-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `c`

### `features/artifact-expressions/default-artifact/c-snapshots/`


### `features/artifact-expressions/default-artifact/`

- `d-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `d`, arrival order
- `d-final.json`: Raw GET /pipelines/{id} body at completion for `d`
- `d-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `d`

### `features/artifact-expressions/default-artifact/d-snapshots/`


### `features/artifact-expressions/default-artifact/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/artifact-expressions/match-artifact/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `04-b-executions.json`: Gate exchange `b-executions`: request (method, path, headers, body) and response (status, headers, body)
- `05-trigger-c.json`: Gate exchange `trigger-c`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/match-artifact/a-snapshots/`


### `features/artifact-expressions/match-artifact/`

- `c-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `c`, arrival order
- `c-final.json`: Raw GET /pipelines/{id} body at completion for `c`
- `c-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `c`

### `features/artifact-expressions/match-artifact/c-snapshots/`


### `features/artifact-expressions/match-artifact/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/artifact-expressions/pipeline-stage/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/pipeline-stage/a-snapshots/`


### `features/artifact-expressions/pipeline-stage/`

- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`

### `features/artifact-expressions/pipeline-stage/child-snapshots/`


### `features/artifact-expressions/pipeline-stage/`

- `parent.json`: parent.json
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `template.json`: Input sent to Spinnaker: `template`

### `features/artifact-expressions/template/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline2.json`: Gate exchange `save-pipeline2`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-trigger-c.json`: Gate exchange `trigger-c`: request (method, path, headers, body) and response (status, headers, body)
- `06-trigger-d.json`: Gate exchange `trigger-d`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/template/a-snapshots/`


### `features/artifact-expressions/template/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/artifact-expressions/template/b-snapshots/`


### `features/artifact-expressions/template/`

- `c-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `c`, arrival order
- `c-final.json`: Raw GET /pipelines/{id} body at completion for `c`
- `c-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `c`

### `features/artifact-expressions/template/c-snapshots/`


### `features/artifact-expressions/template/`

- `d-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `d`, arrival order
- `d-final.json`: Raw GET /pipelines/{id} body at completion for `d`
- `d-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `d`

### `features/artifact-expressions/template/d-snapshots/`


### `features/artifact-expressions/template/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `pipeline2.json`: Input sent to Spinnaker: `pipeline2`
- `template.json`: Input sent to Spinnaker: `template`

### `features/artifact-expressions/template-plan/`

- `01-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `template.json`: Input sent to Spinnaker: `template`

### `features/artifact-expressions/webhook/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/webhook/a-snapshots/`


### `features/artifact-expressions/webhook/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/artifact-expressions/webhook-template/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/artifact-expressions/webhook-template/a-snapshots/`


### `features/artifact-expressions/webhook-template/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `template.json`: Input sent to Spinnaker: `template`

### `features/auth/anonymous/`

- `01-auth-user.json`: Gate exchange `auth-user`: request (method, path, headers, body) and response (status, headers, body)
- `02-auth-user-with-header.json`: Gate exchange `auth-user-with-header`: request (method, path, headers, body) and response (status, headers, body)
- `03-credentials.json`: Gate exchange `credentials`: request (method, path, headers, body) and response (status, headers, body)
- `04-applications.json`: Gate exchange `applications`: request (method, path, headers, body) and response (status, headers, body)
- `05-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `06-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/auth/anonymous/a-snapshots/`


### `features/auth/anonymous/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/expected-artifacts/_setup/`

- `_exchanges.json`: Index of the Gate exchanges in this folder
- `repository-files.json`: Files pushed to the Gitea kustomize repository and the commit

### `features/expected-artifacts/bake-input-artifact-by-id/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/expected-artifacts/bake-input-artifact-by-id-from-trigger/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/expected-artifacts/manual-trigger-bound/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/expected-artifacts/unmatched-no-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-of-config.json`: Gate exchange `executions-of-config`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `service-log-excerpt.json`: service-log-excerpt.json

### `features/expected-artifacts/use-default-artifact/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/expected-artifacts/use-prior-artifact/run-1-with-artifacts/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/expected-artifacts/use-prior-artifact/run-2-without-artifacts/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-art.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/limit-concurrent/absent-plain/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-second-trigger-app-executions.json`: Gate exchange `second-trigger-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-second-trigger-app-executions-active.json`: Gate exchange `second-trigger-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-second-trigger-executions-by-config.json`: Gate exchange `second-trigger-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-second-trigger-a.json`: Gate exchange `second-trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-second-trigger-b.json`: Gate exchange `second-trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/absent-plain/a-snapshots/`


### `features/limit-concurrent/absent-plain/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/absent-plain/b-snapshots/`


### `features/limit-concurrent/absent-plain/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/absent-templated/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-second-trigger-app-executions.json`: Gate exchange `second-trigger-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-second-trigger-app-executions-active.json`: Gate exchange `second-trigger-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-second-trigger-executions-by-config.json`: Gate exchange `second-trigger-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-second-trigger-a.json`: Gate exchange `second-trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-second-trigger-b.json`: Gate exchange `second-trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/absent-templated/a-snapshots/`


### `features/limit-concurrent/absent-templated/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/absent-templated/b-snapshots/`


### `features/limit-concurrent/absent-templated/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `template.json`: Input sent to Spinnaker: `template`

### `features/limit-concurrent/cancel-running-while-one-waits/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-cancel-a.json`: Gate exchange `cancel-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-after-a-canceled-app-executions.json`: Gate exchange `after-a-canceled-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-after-a-canceled-app-executions-active.json`: Gate exchange `after-a-canceled-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-after-a-canceled-executions-by-config.json`: Gate exchange `after-a-canceled-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-after-a-canceled-a.json`: Gate exchange `after-a-canceled-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-after-a-canceled-b.json`: Gate exchange `after-a-canceled-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/cancel-running-while-one-waits/a-snapshots/`


### `features/limit-concurrent/cancel-running-while-one-waits/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/cancel-running-while-one-waits/b-snapshots/`


### `features/limit-concurrent/cancel-running-while-one-waits/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/cancel-waiting/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-cancel-b.json`: Gate exchange `cancel-b`: request (method, path, headers, body) and response (status, headers, body)
- `11-b-canceled-app-executions.json`: Gate exchange `b-canceled-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-b-canceled-app-executions-active.json`: Gate exchange `b-canceled-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-b-canceled-executions-by-config.json`: Gate exchange `b-canceled-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-b-canceled-a.json`: Gate exchange `b-canceled-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-b-canceled-b.json`: Gate exchange `b-canceled-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `17-after-a-app-executions.json`: Gate exchange `after-a-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `18-after-a-app-executions-active.json`: Gate exchange `after-a-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `19-after-a-executions-by-config.json`: Gate exchange `after-a-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `20-after-a-a.json`: Gate exchange `after-a-a`: request (method, path, headers, body) and response (status, headers, body)
- `21-after-a-b.json`: Gate exchange `after-a-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/cancel-waiting/a-snapshots/`


### `features/limit-concurrent/cancel-waiting/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/cancel-waiting/b-snapshots/`


### `features/limit-concurrent/cancel-waiting/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/first-ends-terminal/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-judgment-stop-a.json`: Gate exchange `judgment-stop-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-after-a-terminal-app-executions.json`: Gate exchange `after-a-terminal-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-after-a-terminal-app-executions-active.json`: Gate exchange `after-a-terminal-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-after-a-terminal-executions-by-config.json`: Gate exchange `after-a-terminal-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-after-a-terminal-a.json`: Gate exchange `after-a-terminal-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-after-a-terminal-b.json`: Gate exchange `after-a-terminal-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/first-ends-terminal/a-snapshots/`


### `features/limit-concurrent/first-ends-terminal/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/first-ends-terminal/b-snapshots/`


### `features/limit-concurrent/first-ends-terminal/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/second-trigger-waits/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-b-started-app-executions.json`: Gate exchange `b-started-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-b-started-app-executions-active.json`: Gate exchange `b-started-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-b-started-executions-by-config.json`: Gate exchange `b-started-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-b-started-a.json`: Gate exchange `b-started-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-b-started-b.json`: Gate exchange `b-started-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/second-trigger-waits/a-snapshots/`


### `features/limit-concurrent/second-trigger-waits/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/second-trigger-waits/b-snapshots/`


### `features/limit-concurrent/second-trigger-waits/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/templated-limit-in-template-only/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-second-trigger-app-executions.json`: Gate exchange `second-trigger-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-second-trigger-app-executions-active.json`: Gate exchange `second-trigger-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-second-trigger-executions-by-config.json`: Gate exchange `second-trigger-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-second-trigger-a.json`: Gate exchange `second-trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-second-trigger-b.json`: Gate exchange `second-trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `11-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/templated-limit-in-template-only/a-snapshots/`


### `features/limit-concurrent/templated-limit-in-template-only/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/templated-limit-in-template-only/b-snapshots/`


### `features/limit-concurrent/templated-limit-in-template-only/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `template.json`: Input sent to Spinnaker: `template`

### `features/limit-concurrent/third-trigger-keep-waiting-false/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-trigger-c.json`: Gate exchange `trigger-c`: request (method, path, headers, body) and response (status, headers, body)
- `11-c-triggered-app-executions.json`: Gate exchange `c-triggered-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-c-triggered-app-executions-active.json`: Gate exchange `c-triggered-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-c-triggered-executions-by-config.json`: Gate exchange `c-triggered-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-c-triggered-a.json`: Gate exchange `c-triggered-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-c-triggered-b.json`: Gate exchange `c-triggered-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-c-triggered-c.json`: Gate exchange `c-triggered-c`: request (method, path, headers, body) and response (status, headers, body)
- `17-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `18-after-a-app-executions.json`: Gate exchange `after-a-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `19-after-a-app-executions-active.json`: Gate exchange `after-a-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `20-after-a-executions-by-config.json`: Gate exchange `after-a-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `21-after-a-a.json`: Gate exchange `after-a-a`: request (method, path, headers, body) and response (status, headers, body)
- `22-after-a-b.json`: Gate exchange `after-a-b`: request (method, path, headers, body) and response (status, headers, body)
- `23-after-a-c.json`: Gate exchange `after-a-c`: request (method, path, headers, body) and response (status, headers, body)
- `24-judgment-continue-c.json`: Gate exchange `judgment-continue-c`: request (method, path, headers, body) and response (status, headers, body)
- `25-after-c-app-executions.json`: Gate exchange `after-c-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `26-after-c-app-executions-active.json`: Gate exchange `after-c-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `27-after-c-executions-by-config.json`: Gate exchange `after-c-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `28-after-c-a.json`: Gate exchange `after-c-a`: request (method, path, headers, body) and response (status, headers, body)
- `29-after-c-b.json`: Gate exchange `after-c-b`: request (method, path, headers, body) and response (status, headers, body)
- `30-after-c-c.json`: Gate exchange `after-c-c`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/third-trigger-keep-waiting-false/a-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-false/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/third-trigger-keep-waiting-false/b-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-false/`

- `c-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `c`, arrival order
- `c-final.json`: Raw GET /pipelines/{id} body at completion for `c`
- `c-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `c`

### `features/limit-concurrent/third-trigger-keep-waiting-false/c-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-false/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/third-trigger-keep-waiting-true/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `04-trigger-b.json`: Gate exchange `trigger-b`: request (method, path, headers, body) and response (status, headers, body)
- `05-b-waiting-app-executions.json`: Gate exchange `b-waiting-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `06-b-waiting-app-executions-active.json`: Gate exchange `b-waiting-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `07-b-waiting-executions-by-config.json`: Gate exchange `b-waiting-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `08-b-waiting-a.json`: Gate exchange `b-waiting-a`: request (method, path, headers, body) and response (status, headers, body)
- `09-b-waiting-b.json`: Gate exchange `b-waiting-b`: request (method, path, headers, body) and response (status, headers, body)
- `10-trigger-c.json`: Gate exchange `trigger-c`: request (method, path, headers, body) and response (status, headers, body)
- `11-c-triggered-app-executions.json`: Gate exchange `c-triggered-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `12-c-triggered-app-executions-active.json`: Gate exchange `c-triggered-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `13-c-triggered-executions-by-config.json`: Gate exchange `c-triggered-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `14-c-triggered-a.json`: Gate exchange `c-triggered-a`: request (method, path, headers, body) and response (status, headers, body)
- `15-c-triggered-b.json`: Gate exchange `c-triggered-b`: request (method, path, headers, body) and response (status, headers, body)
- `16-c-triggered-c.json`: Gate exchange `c-triggered-c`: request (method, path, headers, body) and response (status, headers, body)
- `17-judgment-continue-a.json`: Gate exchange `judgment-continue-a`: request (method, path, headers, body) and response (status, headers, body)
- `18-after-a-app-executions.json`: Gate exchange `after-a-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `19-after-a-app-executions-active.json`: Gate exchange `after-a-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `20-after-a-executions-by-config.json`: Gate exchange `after-a-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `21-after-a-a.json`: Gate exchange `after-a-a`: request (method, path, headers, body) and response (status, headers, body)
- `22-after-a-b.json`: Gate exchange `after-a-b`: request (method, path, headers, body) and response (status, headers, body)
- `23-after-a-c.json`: Gate exchange `after-a-c`: request (method, path, headers, body) and response (status, headers, body)
- `24-judgment-continue-b.json`: Gate exchange `judgment-continue-b`: request (method, path, headers, body) and response (status, headers, body)
- `25-after-b-app-executions.json`: Gate exchange `after-b-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `26-after-b-app-executions-active.json`: Gate exchange `after-b-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `27-after-b-executions-by-config.json`: Gate exchange `after-b-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `28-after-b-a.json`: Gate exchange `after-b-a`: request (method, path, headers, body) and response (status, headers, body)
- `29-after-b-b.json`: Gate exchange `after-b-b`: request (method, path, headers, body) and response (status, headers, body)
- `30-after-b-c.json`: Gate exchange `after-b-c`: request (method, path, headers, body) and response (status, headers, body)
- `31-judgment-continue-c.json`: Gate exchange `judgment-continue-c`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/limit-concurrent/third-trigger-keep-waiting-true/a-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-true/`

- `b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `b`, arrival order
- `b-final.json`: Raw GET /pipelines/{id} body at completion for `b`
- `b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `b`

### `features/limit-concurrent/third-trigger-keep-waiting-true/b-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-true/`

- `c-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `c`, arrival order
- `c-final.json`: Raw GET /pipelines/{id} body at completion for `c`
- `c-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `c`

### `features/limit-concurrent/third-trigger-keep-waiting-true/c-snapshots/`


### `features/limit-concurrent/third-trigger-keep-waiting-true/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/limit-concurrent/two-pipelines-same-app/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline2.json`: Gate exchange `save-pipeline2`: request (method, path, headers, body) and response (status, headers, body)
- `03-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `04-stored-config2.json`: Gate exchange `stored-config2`: request (method, path, headers, body) and response (status, headers, body)
- `05-trigger-p1-a.json`: Gate exchange `trigger-p1-a`: request (method, path, headers, body) and response (status, headers, body)
- `06-trigger-p2-a.json`: Gate exchange `trigger-p2-a`: request (method, path, headers, body) and response (status, headers, body)
- `07-trigger-p1-b.json`: Gate exchange `trigger-p1-b`: request (method, path, headers, body) and response (status, headers, body)
- `08-both-running-app-executions.json`: Gate exchange `both-running-app-executions`: request (method, path, headers, body) and response (status, headers, body)
- `09-both-running-app-executions-active.json`: Gate exchange `both-running-app-executions-active`: request (method, path, headers, body) and response (status, headers, body)
- `10-both-running-executions-by-config.json`: Gate exchange `both-running-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `11-both-running-executions-by-config.json`: Gate exchange `both-running-executions-by-config`: request (method, path, headers, body) and response (status, headers, body)
- `12-both-running-p1-a.json`: Gate exchange `both-running-p1-a`: request (method, path, headers, body) and response (status, headers, body)
- `13-both-running-p2-a.json`: Gate exchange `both-running-p2-a`: request (method, path, headers, body) and response (status, headers, body)
- `14-both-running-p1-b.json`: Gate exchange `both-running-p1-b`: request (method, path, headers, body) and response (status, headers, body)
- `15-judgment-continue-p1-a.json`: Gate exchange `judgment-continue-p1-a`: request (method, path, headers, body) and response (status, headers, body)
- `16-judgment-continue-p2-a.json`: Gate exchange `judgment-continue-p2-a`: request (method, path, headers, body) and response (status, headers, body)
- `17-judgment-continue-p1-b.json`: Gate exchange `judgment-continue-p1-b`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `p1-a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `p1-a`, arrival order
- `p1-a-final.json`: Raw GET /pipelines/{id} body at completion for `p1-a`
- `p1-a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `p1-a`

### `features/limit-concurrent/two-pipelines-same-app/p1-a-snapshots/`


### `features/limit-concurrent/two-pipelines-same-app/`

- `p1-b-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `p1-b`, arrival order
- `p1-b-final.json`: Raw GET /pipelines/{id} body at completion for `p1-b`
- `p1-b-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `p1-b`

### `features/limit-concurrent/two-pipelines-same-app/p1-b-snapshots/`


### `features/limit-concurrent/two-pipelines-same-app/`

- `p2-a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `p2-a`, arrival order
- `p2-a-final.json`: Raw GET /pipelines/{id} body at completion for `p2-a`
- `p2-a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `p2-a`

### `features/limit-concurrent/two-pipelines-same-app/p2-a-snapshots/`


### `features/limit-concurrent/two-pipelines-same-app/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `pipeline2.json`: Input sent to Spinnaker: `pipeline2`

### `features/rollouts-controller/initial-create/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/initial-create/run-snapshots/`


### `features/rollouts-controller/initial-create/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/rollouts-controller/never-ready-initial/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/never-ready-initial/run-snapshots/`


### `features/rollouts-controller/never-ready-initial/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/rollouts-controller/never-ready-update/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/never-ready-update/run-snapshots/`


### `features/rollouts-controller/never-ready-update/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/rollouts-controller/never-ready-update-setup-rev-1/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/never-ready-update-setup-rev-1/run-snapshots/`


### `features/rollouts-controller/never-ready-update-setup-rev-1/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/rollouts-controller/second-deploy-while-paused/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/second-deploy-while-paused/run-snapshots/`


### `features/rollouts-controller/second-deploy-while-paused/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/rollouts-controller/update-canary-pauses/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-at-stage-final-clouddriver-manifest.json`: Gate exchange `at-stage-final-clouddriver-manifest`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `at-stage-final-rollout.yaml`: at-stage-final-rollout.yaml
- `before-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rollout-timeline.json`: rollout-timeline.json
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-ro.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

### `features/rollouts-controller/update-canary-pauses/run-snapshots/`


### `features/rollouts-controller/update-canary-pauses/`

- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/run-job/failure-exit-code/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `after-45s-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `after-45s`
- `before-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/run-job/no-property-file-generate-name/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `after-45s-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `after-45s`
- `before-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/run-job/same-name-second-run/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `after-45s-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `after-45s`
- `before-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/run-job/success-property-file/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `after-45s-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `after-45s`
- `before-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/run-job/ttl-seconds-after-finished-0/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `after-45s-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `after-45s`
- `before-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-job.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/deploy-manifest-never-ready/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-to.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-to.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/execution-window-closed/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-while-waiting-for-window.json`: Gate exchange `while-waiting-for-window`: request (method, path, headers, body) and response (status, headers, body)
- `04-cancel.json`: Gate exchange `cancel`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/manual-judgment/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/wait/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/wait-fail-pipeline-false/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/timeouts/webhook-wait-for-completion/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `features/triggers/_webhook-setup/`

- `01-save-hook-target.json`: Gate exchange `save-hook-target`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-hook-disabled.json`: Gate exchange `save-hook-disabled`: request (method, path, headers, body) and response (status, headers, body)
- `03-save-hook-any.json`: Gate exchange `save-hook-any`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `artifact-source.json`: artifact-source.json
- `pipeline-hook-any.json`: Input sent to Spinnaker: `pipeline-hook-any`
- `pipeline-hook-disabled.json`: Input sent to Spinnaker: `pipeline-hook-disabled`
- `pipeline-hook-target.json`: Input sent to Spinnaker: `pipeline-hook-target`

### `features/triggers/manual-declared-triggers-and-notifications/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/triggers/manual-declared-triggers-and-notifications/a-snapshots/`


### `features/triggers/manual-declared-triggers-and-notifications/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/triggers/manual-no-triggers/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-stored-config.json`: Gate exchange `stored-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger-a.json`: Gate exchange `trigger-a`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/triggers/manual-no-triggers/a-snapshots/`


### `features/triggers/manual-no-triggers/`

- `pipeline.json`: Input sent to Spinnaker: `pipeline`

### `features/triggers/webhook-constraint-mismatch/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder

### `features/triggers/webhook-disabled-trigger/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder

### `features/triggers/webhook-matching-missing-artifact/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder

### `features/triggers/webhook-matching-with-artifacts/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/triggers/webhook-matching-with-artifacts/a-snapshots/`


### `features/triggers/webhook-no-constraints-embedded-artifact/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `a-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `a`, arrival order
- `a-final.json`: Raw GET /pipelines/{id} body at completion for `a`
- `a-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `a`

### `features/triggers/webhook-no-constraints-embedded-artifact/a-snapshots/`


### `features/triggers/webhook-unknown-source/`

- `01-executions-before.json`: Gate exchange `executions-before`: request (method, path, headers, body) and response (status, headers, body)
- `02-webhook.json`: Gate exchange `webhook`: request (method, path, headers, body) and response (status, headers, body)
- `03-executions-after.json`: Gate exchange `executions-after`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder

### `features/versions/`

- `pods-image-ids.json`: pods-image-ids.json
- `artifact-expressions/default-artifact/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/default-artifact/b-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/default-artifact/c-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/default-artifact/d-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/match-artifact/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/match-artifact/c-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/pipeline-stage/a-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/pipeline-stage/child-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/template/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/template/b-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/template/c-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/template/d-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/webhook-template/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `artifact-expressions/webhook/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `auth/anonymous/a-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/absent-plain/a-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/absent-plain/b-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/absent-templated/a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/absent-templated/b-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/cancel-running-while-one-waits/a-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/cancel-running-while-one-waits/b-snapshots/` (5 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/cancel-waiting/a-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/cancel-waiting/b-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/first-ends-terminal/a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/first-ends-terminal/b-snapshots/` (6 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/second-trigger-waits/a-snapshots/` (6 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/second-trigger-waits/b-snapshots/` (5 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/templated-limit-in-template-only/a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/templated-limit-in-template-only/b-snapshots/` (5 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-false/a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-false/b-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-false/c-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-true/a-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-true/b-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/third-trigger-keep-waiting-true/c-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/two-pipelines-same-app/p1-a-snapshots/` (4 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/two-pipelines-same-app/p1-b-snapshots/` (5 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `limit-concurrent/two-pipelines-same-app/p2-a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/initial-create/run-snapshots/` (9 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/never-ready-initial/run-snapshots/` (7 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/never-ready-update-setup-rev-1/run-snapshots/` (8 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/never-ready-update/run-snapshots/` (6 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/second-deploy-while-paused/run-snapshots/` (6 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `rollouts-controller/update-canary-pauses/run-snapshots/` (8 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `triggers/manual-declared-triggers-and-notifications/a-snapshots/` (2 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `triggers/manual-no-triggers/a-snapshots/` (3 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `triggers/webhook-matching-with-artifacts/a-snapshots/` (5 files): raw GET /pipelines/{id} bodies, one per distinct status state
- `triggers/webhook-no-constraints-embedded-artifact/a-snapshots/` (1 files): raw GET /pipelines/{id} bodies, one per distinct status state

## A. `gate-api/` (86 files)

Produced by `pocs/golden/a_gate_api.py`. Gate API shapes: credentials, applications, v2 templates, plan, save, triggers (name, id, v2), listing, cancel, error cases.

- `01-applications-initial.json`: Gate exchange `applications-initial`: request (method, path, headers, body) and response (status, headers, body)
- `02-credentials.json`: Gate exchange `credentials`: request (method, path, headers, body) and response (status, headers, body)
- `03-credentials-expand.json`: Gate exchange `credentials-expand`: request (method, path, headers, body) and response (status, headers, body)
- `04-credential-target-a.json`: Gate exchange `credential-target-a`: request (method, path, headers, body) and response (status, headers, body)
- `05-artifact-credentials.json`: Gate exchange `artifact-credentials`: request (method, path, headers, body) and response (status, headers, body)
- `06-save-pipeline-unknown-application.json`: Gate exchange `save-pipeline-unknown-application`: request (method, path, headers, body) and response (status, headers, body)
- `07-pipeline-configs-unknown-application.json`: Gate exchange `pipeline-configs-unknown-application`: request (method, path, headers, body) and response (status, headers, body)
- `08-application-unknown.json`: Gate exchange `application-unknown`: request (method, path, headers, body) and response (status, headers, body)
- `09-applications-after-orphan-save.json`: Gate exchange `applications-after-orphan-save`: request (method, path, headers, body) and response (status, headers, body)
- `10-create-application.json`: Gate exchange `create-application`: request (method, path, headers, body) and response (status, headers, body)
- `11-create-application-task.json`: Gate exchange `create-application-task`: request (method, path, headers, body) and response (status, headers, body)
- `12-application.json`: Gate exchange `application`: request (method, path, headers, body) and response (status, headers, body)
- `13-applications.json`: Gate exchange `applications`: request (method, path, headers, body) and response (status, headers, body)
- `14-template-create.json`: Gate exchange `template-create`: request (method, path, headers, body) and response (status, headers, body)
- `15-template-list.json`: Gate exchange `template-list`: request (method, path, headers, body) and response (status, headers, body)
- `16-template-list-scopes.json`: Gate exchange `template-list-scopes`: request (method, path, headers, body) and response (status, headers, body)
- `17-template-get.json`: Gate exchange `template-get`: request (method, path, headers, body) and response (status, headers, body)
- `18-template-update.json`: Gate exchange `template-update`: request (method, path, headers, body) and response (status, headers, body)
- `19-template-get-after-update.json`: Gate exchange `template-get-after-update`: request (method, path, headers, body) and response (status, headers, body)
- `20-template-create-tagged.json`: Gate exchange `template-create-tagged`: request (method, path, headers, body) and response (status, headers, body)
- `21-template-get-tag.json`: Gate exchange `template-get-tag`: request (method, path, headers, body) and response (status, headers, body)
- `22-template-versions.json`: Gate exchange `template-versions`: request (method, path, headers, body) and response (status, headers, body)
- `23-template-dependents-before.json`: Gate exchange `template-dependents-before`: request (method, path, headers, body) and response (status, headers, body)
- `24-template-create-duplicate.json`: Gate exchange `template-create-duplicate`: request (method, path, headers, body) and response (status, headers, body)
- `25-template-create-throwaway.json`: Gate exchange `template-create-throwaway`: request (method, path, headers, body) and response (status, headers, body)
- `26-template-delete.json`: Gate exchange `template-delete`: request (method, path, headers, body) and response (status, headers, body)
- `27-template-get-deleted.json`: Gate exchange `template-get-deleted`: request (method, path, headers, body) and response (status, headers, body)
- `28-template-get-unknown.json`: Gate exchange `template-get-unknown`: request (method, path, headers, body) and response (status, headers, body)
- `29-template-create-wrong-schema.json`: Gate exchange `template-create-wrong-schema`: request (method, path, headers, body) and response (status, headers, body)
- `30-template-create-malformed-json.json`: Gate exchange `template-create-malformed-json`: request (method, path, headers, body) and response (status, headers, body)
- `31-template-create-missing-id.json`: Gate exchange `template-create-missing-id`: request (method, path, headers, body) and response (status, headers, body)
- `32-template-v1-list.json`: Gate exchange `template-v1-list`: request (method, path, headers, body) and response (status, headers, body)
- `33-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `34-plan-missing-variable.json`: Gate exchange `plan-missing-variable`: request (method, path, headers, body) and response (status, headers, body)
- `35-plan-unknown-template.json`: Gate exchange `plan-unknown-template`: request (method, path, headers, body) and response (status, headers, body)
- `36-save-templated-pipeline.json`: Gate exchange `save-templated-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `37-pipeline-configs.json`: Gate exchange `pipeline-configs`: request (method, path, headers, body) and response (status, headers, body)
- `38-pipeline-config.json`: Gate exchange `pipeline-config`: request (method, path, headers, body) and response (status, headers, body)
- `39-template-dependents-after.json`: Gate exchange `template-dependents-after`: request (method, path, headers, body) and response (status, headers, body)
- `40-trigger-by-name.json`: Gate exchange `trigger-by-name`: request (method, path, headers, body) and response (status, headers, body)
- `41-trigger-by-id.json`: Gate exchange `trigger-by-id`: request (method, path, headers, body) and response (status, headers, body)
- `42-trigger-v2.json`: Gate exchange `trigger-v2`: request (method, path, headers, body) and response (status, headers, body)
- `43-trigger-missing-required-parameter.json`: Gate exchange `trigger-missing-required-parameter`: request (method, path, headers, body) and response (status, headers, body)
- `44-trigger-no-body.json`: Gate exchange `trigger-no-body`: request (method, path, headers, body) and response (status, headers, body)
- `45-trigger-unknown-pipeline.json`: Gate exchange `trigger-unknown-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `46-trigger-unknown-application.json`: Gate exchange `trigger-unknown-application`: request (method, path, headers, body) and response (status, headers, body)
- `47-trigger-malformed-body.json`: Gate exchange `trigger-malformed-body`: request (method, path, headers, body) and response (status, headers, body)
- `48-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `49-executions-limit-1.json`: Gate exchange `executions-limit-1`: request (method, path, headers, body) and response (status, headers, body)
- `50-executions-statuses-succeeded.json`: Gate exchange `executions-statuses-succeeded`: request (method, path, headers, body) and response (status, headers, body)
- `51-executions-statuses-terminal-running.json`: Gate exchange `executions-statuses-terminal-running`: request (method, path, headers, body) and response (status, headers, body)
- `52-executions-expand-false.json`: Gate exchange `executions-expand-false`: request (method, path, headers, body) and response (status, headers, body)
- `53-executions-unknown-application.json`: Gate exchange `executions-unknown-application`: request (method, path, headers, body) and response (status, headers, body)
- `54-execution-get.json`: Gate exchange `execution-get`: request (method, path, headers, body) and response (status, headers, body)
- `55-execution-get-unknown.json`: Gate exchange `execution-get-unknown`: request (method, path, headers, body) and response (status, headers, body)
- `56-evaluate-expression.json`: Gate exchange `evaluate-expression`: request (method, path, headers, body) and response (status, headers, body)
- `57-save-slow-pipeline.json`: Gate exchange `save-slow-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `58-trigger-slow.json`: Gate exchange `trigger-slow`: request (method, path, headers, body) and response (status, headers, body)
- `59-cancel.json`: Gate exchange `cancel`: request (method, path, headers, body) and response (status, headers, body)
- `60-cancel-again-after-terminal.json`: Gate exchange `cancel-again-after-terminal`: request (method, path, headers, body) and response (status, headers, body)
- `61-cancel-unknown.json`: Gate exchange `cancel-unknown`: request (method, path, headers, body) and response (status, headers, body)
- `62-save-unknown-template.json`: Gate exchange `save-unknown-template`: request (method, path, headers, body) and response (status, headers, body)
- `63-save-missing-variable.json`: Gate exchange `save-missing-variable`: request (method, path, headers, body) and response (status, headers, body)
- `64-save-malformed-body.json`: Gate exchange `save-malformed-body`: request (method, path, headers, body) and response (status, headers, body)
- `65-save-no-name.json`: Gate exchange `save-no-name`: request (method, path, headers, body) and response (status, headers, body)
- `66-trigger-ref-api-missing-var.json`: Gate exchange `trigger-ref-api-missing-var`: request (method, path, headers, body) and response (status, headers, body)
- `67-pipeline-configs-final.json`: Gate exchange `pipeline-configs-final`: request (method, path, headers, body) and response (status, headers, body)
- `68-pipeline-delete.json`: Gate exchange `pipeline-delete`: request (method, path, headers, body) and response (status, headers, body)
- `69-pipeline-delete-unknown.json`: Gate exchange `pipeline-delete-unknown`: request (method, path, headers, body) and response (status, headers, body)
- `70-save-existing-name-without-id.json`: Gate exchange `save-existing-name-without-id`: request (method, path, headers, body) and response (status, headers, body)
- `71-save-existing-name-with-id.json`: Gate exchange `save-existing-name-with-id`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `exec-by-id-final.json`: Raw GET /pipelines/{id} body at completion for `exec-by-id`
- `exec-by-id-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-by-id`
- `exec-by-name-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `exec-by-name`, arrival order
- `exec-by-name-final.json`: Raw GET /pipelines/{id} body at completion for `exec-by-name`
- `exec-by-name-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-by-name`
- `exec-canceled-final.json`: Raw GET /pipelines/{id} body at completion for `exec-canceled`
- `exec-canceled-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-canceled`
- `exec-missing-required-parameter-final.json`: Raw GET /pipelines/{id} body at completion for `exec-missing-required-parameter`
- `exec-missing-required-parameter-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-missing-required-parameter`
- `exec-no-body-final.json`: Raw GET /pipelines/{id} body at completion for `exec-no-body`
- `exec-no-body-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-no-body`
- `exec-v2-trigger-final.json`: Raw GET /pipelines/{id} body at completion for `exec-v2-trigger`
- `exec-v2-trigger-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `exec-v2-trigger`
- `visibility-timing.json`: Measured delay between pipeline save and Gate serving the config

## H. `github-artifact/` (9 files)

Produced by `pocs/golden/h_github_artifact.py`. github/file artifacts served by Mockyard's GHES emulator.

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `ghes-requests.json`: Requests Clouddriver sent to the GHES emulator (host-side recording proxy)
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-gh-raw.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-objects-golden-gh.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`

## B. `reference/` (21 files)

Produced by `pocs/golden/b_reference.py`. Reference v2-template pipeline: webhook then two parallel deployManifest stages (target-a, target-b), full polling snapshots.

- `01-template.json`: Gate exchange `template`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `03-pipeline-config.json`: Gate exchange `pipeline-config`: request (method, path, headers, body) and response (status, headers, body)
- `04-run1-trigger.json`: Gate exchange `run1-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `manifest-rollout.yaml`: Input sent to Spinnaker: `manifest-rollout`
- `pipeline-instance.json`: Input sent to Spinnaker: `pipeline-instance`
- `run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1`, arrival order
- `run1-final.json`: Raw GET /pipelines/{id} body at completion for `run1`
- `run1-objects-golden-ref-b.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-objects-golden-ref.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1`

### `reference/run1-snapshots/`

- `run1-stages.json`: Derived: per-stage context/outputs/tasks view of `run1-final.json`
- `run1-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run1`
- `run1-snapshots/` (7 files): raw GET /pipelines/{id} bodies, one per distinct status state

## S2. `stages/` (523 files)

Produced by `pocs/golden/j_preconditions.py, k_wait_judgment.py, m_manifests.py, p_bake.py, q_child_pipeline.py, r_composite.py, s_expressions2.py (session 2)`. Session 2: checkPreconditions, wait, manualJudgment, findArtifactsFromResource, patchManifest, deleteManifest, bakeManifest (Kustomize), pipeline, a composite v2 template, stage helper expressions, versions with Rosco.


### `stages/bake-manifest/base-only/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/bake-manifest/broken-kustomization/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/bake-manifest/missing-kustomization-path/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/bake-manifest/overlay-first-bake-timeout/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `repository-files-at-commit.json`: Files pushed to the Gitea kustomize repository and the commit
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/bake-manifest/overlay-then-deploy/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-bake.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/bake-manifest/`

- `repository-files.json`: Files pushed to the Gitea kustomize repository and the commit

### `stages/check-preconditions/cluster-size/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-pre.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-pre.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/complete-other-branches-then-fail/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-contexts/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-delimiters-fail/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-delimiters-pass/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-fail-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-fail-failpipeline-false/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-fail-failpipeline-true/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-fail-no-message/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-pass-several/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-pass-single/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-result-types/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/expression-several-one-fails/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/parallel-branch-fail-default/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/precondition-continue-pipeline/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/stage-enabled-false/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/stage-level-failure-flags/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/stage-status/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/check-preconditions/template-gated-fail/`

- `01-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-pre-t-b.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `before-objects-golden-pre-t.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-pre-t-b.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-objects-golden-pre-t.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`
- `template.json`: Input sent to Spinnaker: `template`

### `stages/check-preconditions/template-gated-pass/`

- `01-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-pre-t-b.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `before-objects-golden-pre-t.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-pre-t-b.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-objects-golden-pre-t.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`
- `template.json`: Input sent to Spinnaker: `template`

### `stages/composite/mid-pipeline-failure/`

- `01-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-legacy-b.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `before-objects-golden-legacy.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-legacy-b.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-objects-golden-legacy.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`
- `template.json`: Input sent to Spinnaker: `template`

### `stages/composite/`

- `repository-files.json`: Files pushed to the Gitea kustomize repository and the commit

### `stages/composite/success/`

- `01-plan.json`: Gate exchange `plan`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-legacy-b.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `before-objects-golden-legacy.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `rosco-clouddriver-requests.json`: Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy
- `rosco-requests.json`: Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-legacy-b.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-objects-golden-legacy.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`
- `template.json`: Input sent to Spinnaker: `template`

### `stages/delete-manifest/label-and-dynamic/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-del.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-del.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/delete-manifest/static/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-del.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-del.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/expressions/stage-helpers/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-exprs2.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-exprs2.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/find-artifacts-from-resource/not-found/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-find.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-find.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/find-artifacts-from-resource/static-and-dynamic/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-find.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-find.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/manual-judgment/cancel-while-waiting/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-cancel.json`: Gate exchange `cancel`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/manual-judgment/continue/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-while-waiting.json`: Gate exchange `while-waiting`: request (method, path, headers, body) and response (status, headers, body)
- `04-judgment-continue.json`: Gate exchange `judgment-continue`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/manual-judgment/continue-no-inputs/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-while-waiting.json`: Gate exchange `while-waiting`: request (method, path, headers, body) and response (status, headers, body)
- `04-judgment-continue.json`: Gate exchange `judgment-continue`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/manual-judgment/stop/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-while-waiting.json`: Gate exchange `while-waiting`: request (method, path, headers, body) and response (status, headers, body)
- `04-judgment-stop.json`: Gate exchange `judgment-stop`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/manual-judgment/stop-failpipeline-false/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-while-waiting.json`: Gate exchange `while-waiting`: request (method, path, headers, body) and response (status, headers, body)
- `04-judgment-stop.json`: Gate exchange `judgment-stop`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/patch-manifest/invalid-json-patch/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/patch-manifest/missing-object/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/patch-manifest/strategies/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-objects-golden-patch.yaml`: `kubectl get -o yaml` of deployed objects after `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/cancel-parent-while-child-runs/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-cancel-parent.json`: Gate exchange `cancel-parent`: request (method, path, headers, body) and response (status, headers, body)
- `05-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/child-failure-continue/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/child-failure-default/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/child-failure-failpipeline-false/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/child-success-no-wait/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/pipeline/child-success-wait/`

- `01-save-child.json`: Gate exchange `save-child`: request (method, path, headers, body) and response (status, headers, body)
- `02-save-parent.json`: Gate exchange `save-parent`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `04-executions-list.json`: Gate exchange `executions-list`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `child-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `child`, arrival order
- `child-final.json`: Raw GET /pipelines/{id} body at completion for `child`
- `child-pipeline.json`: Input: the child pipeline config
- `child-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `child`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/versions/`

- `kubernetes-version.json`: kubernetes-version.json
- `node-images.json`: node-images.json
- `pods-image-ids.json`: pods-image-ids.json
- `service-runtime-info.json`: service-runtime-info.json
- `spinnaker-config.yaml`: spinnaker-config.yaml
- `spinnaker-deployments.yaml`: spinnaker-deployments.yaml

### `stages/wait/expression-wait-time/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/wait/short/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/wait/skip-remaining-wait/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-stage-before-skip.json`: Gate exchange `stage-before-skip`: request (method, path, headers, body) and response (status, headers, body)
- `04-skip-remaining-wait.json`: Gate exchange `skip-remaining-wait`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

### `stages/wait/zero-and-missing/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run`, arrival order
- `run-final.json`: Raw GET /pipelines/{id} body at completion for `run`
- `run-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run`
- `run-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run`

## C. `variants/` (82 files)

Produced by `pocs/golden/c_variants.py`. Sequential template, ConfigMap/Secret versioning, namespaceOverride, skipExpressionEvaluation, re-runs.


### `variants/configmap-versioning/`

- `01-run1-initial-save.json`: Gate exchange `run1-initial-save`: request (method, path, headers, body) and response (status, headers, body)
- `02-run1-initial-trigger.json`: Gate exchange `run1-initial-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-run2-unchanged-save.json`: Gate exchange `run2-unchanged-save`: request (method, path, headers, body) and response (status, headers, body)
- `04-run2-unchanged-trigger.json`: Gate exchange `run2-unchanged-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `05-run3-changed-save.json`: Gate exchange `run3-changed-save`: request (method, path, headers, body) and response (status, headers, body)
- `06-run3-changed-trigger.json`: Gate exchange `run3-changed-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `run1-initial-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1-initial`, arrival order
- `run1-initial-final.json`: Raw GET /pipelines/{id} body at completion for `run1-initial`
- `run1-initial-manifest.yaml`: run1-initial-manifest.yaml
- `run1-initial-objects.yaml`: `kubectl get -o yaml` of deployed objects after `run1-initial`
- `run1-initial-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1-initial`
- `run2-unchanged-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run2-unchanged`, arrival order
- `run2-unchanged-final.json`: Raw GET /pipelines/{id} body at completion for `run2-unchanged`
- `run2-unchanged-manifest.yaml`: run2-unchanged-manifest.yaml
- `run2-unchanged-objects.yaml`: `kubectl get -o yaml` of deployed objects after `run2-unchanged`
- `run2-unchanged-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run2-unchanged`
- `run3-changed-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run3-changed`, arrival order
- `run3-changed-final.json`: Raw GET /pipelines/{id} body at completion for `run3-changed`
- `run3-changed-manifest.yaml`: run3-changed-manifest.yaml
- `run3-changed-objects.yaml`: `kubectl get -o yaml` of deployed objects after `run3-changed`
- `run3-changed-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run3-changed`

### `variants/namespace-override/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1`, arrival order
- `run1-final.json`: Raw GET /pipelines/{id} body at completion for `run1`
- `run1-objects-golden-ovr.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1`

### `variants/rerun/`

- `01-save-pipeline-rev1.json`: Gate exchange `save-pipeline-rev1`: request (method, path, headers, body) and response (status, headers, body)
- `02-run2-unchanged-trigger.json`: Gate exchange `run2-unchanged-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `03-save-pipeline-rev2.json`: Gate exchange `save-pipeline-rev2`: request (method, path, headers, body) and response (status, headers, body)
- `04-run3-changed-trigger.json`: Gate exchange `run3-changed-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `before-objects.yaml`: `kubectl get -o yaml` of deployed objects after `before`
- `manifest-rev2.yaml`: Input sent to Spinnaker: `manifest-rev2`
- `run2-unchanged-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run2-unchanged`, arrival order
- `run2-unchanged-final.json`: Raw GET /pipelines/{id} body at completion for `run2-unchanged`
- `run2-unchanged-objects-golden-ref-b.yaml`: `kubectl get -o yaml` of deployed objects after `run2-unchanged`
- `run2-unchanged-objects-golden-ref.yaml`: `kubectl get -o yaml` of deployed objects after `run2-unchanged`
- `run2-unchanged-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run2-unchanged`
- `run2-unchanged-stages.json`: Derived: per-stage context/outputs/tasks view of `run2-unchanged-final.json`
- `run2-unchanged-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run2-unchanged`
- `run3-changed-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run3-changed`, arrival order
- `run3-changed-final.json`: Raw GET /pipelines/{id} body at completion for `run3-changed`
- `run3-changed-objects-golden-ref-b.yaml`: `kubectl get -o yaml` of deployed objects after `run3-changed`
- `run3-changed-objects-golden-ref.yaml`: `kubectl get -o yaml` of deployed objects after `run3-changed`
- `run3-changed-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run3-changed`
- `run3-changed-stages.json`: Derived: per-stage context/outputs/tasks view of `run3-changed-final.json`
- `run3-changed-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run3-changed`

### `variants/sequential/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-run1-trigger.json`: Gate exchange `run1-trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `pipeline-instance.json`: Input sent to Spinnaker: `pipeline-instance`
- `run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1`, arrival order
- `run1-final.json`: Raw GET /pipelines/{id} body at completion for `run1`
- `run1-objects-golden-seq-b.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-objects-golden-seq.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1`
- `run1-stages.json`: Derived: per-stage context/outputs/tasks view of `run1-final.json`
- `run1-webhook-requests.json`: Raw HTTP requests received by the sink from webhook stages during `run1`
- `template.json`: Input sent to Spinnaker: `template`

### `variants/skip-expression-evaluation/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-pipeline-config.json`: Gate exchange `pipeline-config`: request (method, path, headers, body) and response (status, headers, body)
- `03-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `artifact-manifest-template.yaml`: Input sent to Spinnaker: `artifact-manifest-template`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1`, arrival order
- `run1-final.json`: Raw GET /pipelines/{id} body at completion for `run1`
- `run1-objects-golden-expr.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1`

### `variants/skip-expression-evaluation-safe/`

- `01-save-pipeline.json`: Gate exchange `save-pipeline`: request (method, path, headers, body) and response (status, headers, body)
- `02-trigger.json`: Gate exchange `trigger`: request (method, path, headers, body) and response (status, headers, body)
- `_exchanges.json`: Index of the Gate exchanges in this folder
- `artifact-manifest-template.yaml`: Input sent to Spinnaker: `artifact-manifest-template`
- `pipeline.json`: Input sent to Spinnaker: `pipeline`
- `run1-echo-events.json`: Slimmed Echo REST deliveries (all four endpoint configurations) for `run1`, arrival order
- `run1-final.json`: Raw GET /pipelines/{id} body at completion for `run1`
- `run1-objects-golden-expr2.yaml`: `kubectl get -o yaml` of deployed objects after `run1`
- `run1-polling.json`: Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{id} for `run1`

## G. `versions/` (6 files)

Produced by `pocs/golden/g_versions.py`. Image identities, bundled tool versions, effective configuration.

- `kubernetes-version.json`: kubernetes-version.json
- `node-images.json`: node-images.json
- `pods-image-ids.json`: pods-image-ids.json
- `service-runtime-info.json`: service-runtime-info.json
- `spinnaker-config.yaml`: spinnaker-config.yaml
- `spinnaker-deployments.yaml`: spinnaker-deployments.yaml

