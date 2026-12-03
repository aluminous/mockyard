# The reference scenario

The reference scenario is the end-to-end proof that Mockyard does its job: a release flow
like the owner's (GitHub Enterprise -> release API -> Spinnaker -> Argo Rollouts in two
clusters -> notifications back -> PR comment) runs on real Kind clusters with real Argo
Rollouts, Istio and `kubectl`, while GHES and Spinnaker are Mockyard's emulators. The
application under test is the stand-in release API (docs/standin.md), which uses every
integration path the real release backend uses. Everything lives in
`examples/reference/` (Mockyard repository: `examples/reference/`); the tests are
`tests/live/test_live_reference.py` (three clusters) and
`tests/live/test_live_reference_single.py` (single-cluster mode, plus the Spinnaker emulator's
`KubectlDeployer` on a real cluster).

## What it demonstrates

1. A developer merges a pull request in `acme/release-app` (GHES emulator). The release App
   (id 301, installed on org `acme`) delivers `pull_request` `closed` (merged) to the stand-in,
   signed with the App's webhook secret.
2. The stand-in authenticates as the App (JWT -> installation token), reads the PR, the merge
   commit and `main` from GHES, then through Gate (`http://gate`, the Spinnaker emulator)
   ensures the application `release-app`, creates or updates the v2 template
   `standin-release`, saves the templated pipeline `deploy-release-app` with the merge commit
   as `manifestRef`, waits until it is readable and triggers it.
3. The pipeline's `webhook` stage calls the stand-in back (`/spinnaker/webhook-stage`); then two
   `deployManifest` stages run in parallel, one per account (`target-a`, `target-b`): each
   fetches `manifests/rollout.yaml` from GHES **at the merge commit**
   (`http://ghes.acme.test/acme/release-app/raw/<sha>/manifests/rollout.yaml`), adds what
   real Spinnaker 1.25.4 adds (labels `app.kubernetes.io/managed-by: spinnaker`, `name`;
   annotations `artifact.spinnaker.io/*`, `moniker.spinnaker.io/*`, kubectl's
   last-applied configuration; on the pod template too) and applies it with the emulator's
   own `kubectl` to the account's cluster. Echo events of every stage go to the stand-in.
4. In each target, Argo Rollouts reconciles the Rollout with Istio traffic routing (stable and
   canary Services, a VirtualService on the mockyard Gateway); a new pod template goes through
   `setWeight: 50` and a 15 s timed pause, so a release completes without manual promotion.
   The targets' notification ConfigMap posts step-completed and completed to the stand-in in
   the hub (`/rollouts/<cluster>`).
5. The stand-in reads both Rollouts through its kubeconfig (contexts `target-a`, `target-b`)
   and marks the release `rolled_out` only when the execution SUCCEEDED **and** both
   Rollouts are Healthy; it then comments `Deployed <sha> to target-a, target-b` on the PR.

The failure paths the harness exists for are tests too: a webhook-stage failure (nothing
deployed), a deploy that fails in one cluster only (the ledger shows which cluster has the new
version), and a kubeconfig context name the application does not expect.

## The topology and configuration

`examples/reference/mockyard.yaml` (single-cluster: `mockyard-single.yaml`):

| Section | What it does here |
|---|---|
| `clusters` | `hub` (role hub) and `target-a`, `target-b` (role target: Argo Rollouts 1.8.3 and Istio 1.25.5 installed); single-cluster: `main` with roles `[hub, target]` |
| `kubeconfigs` | Secret `app/target-kubeconfig` for the stand-in, contexts `target-a`, `target-b` (cluster-admin tokens, servers = the nodes' DNS names) |
| `spinnaker.accounts` | the Spinnaker emulator's accounts `target-a -> target-a`, `target-b -> target-b`: Mockyard builds Secret `mockyard-system/spinnaker-kubeconfig`, mounts it into the `spinnaker` container and writes `share/config/spinnaker/accounts.yaml` (docs/topology.md, "Spinnaker accounts") |
| `app` | the stand-in's Service `app/release-api:8080`, health `/healthz`, reset `/admin/reset`: `yard.app` and the last step of `yard.reset()` |
| `expose` | `rollouts-sink.corp.test:30090` in the targets -> the stand-in's `rollouts-sink` Service (the notifications) |
| `images` | `python:3.12-alpine` (the released pods and the probe); everything else comes from the components and the emulator image |
| `emulators.config` | `config/`: `ghes.yaml` + the seed of `acme/release-app`, `spinnaker/spinnaker.yaml` (timing scale 0.2), `spinnaker/echo.yaml` (Echo -> the stand-in) |
| `hub_setup` | ConfigMap `standin-config` (`standin/standin.yaml`, `standin/template.json`, unrendered) and `k8s/standin.yaml` (Deployment `release-api` from the emulator image, Services `release-api` and `rollouts-sink`) |
| `target_setup` | `setup/namespace.yaml` (the fixed namespace `release-app`) and `setup/rollouts-notifications.yaml` (the owner's notification ConfigMap, `${expose.rollouts-sink.url}/rollouts/${cluster}`) |

Files:

```
examples/reference/
  mockyard.yaml, mockyard-single.yaml     the two topologies
  config/ghes.yaml                        org acme, users, repo acme/release-app, App 301
  config/ghes/repos/acme/release-app/     seed: README.md, manifests/rollout.yaml
  config/spinnaker/spinnaker.yaml         timing scale, strict compatibility report
  config/spinnaker/echo.yaml              one unwrapped REST endpoint: the stand-in
  standin/standin.yaml                    the stand-in (GHES, Gate, kube targets, timeouts)
  standin/standin-single.yaml             single-cluster: per-account namespaces
  standin/template.json                   the v2 template: webhook -> deployA | deployB
  k8s/standin.yaml                        the application's Deployment and Services
  setup/namespace.yaml                    target_setup: namespace release-app
  setup/rollouts-notifications.yaml       target_setup: the notification ConfigMap
  setup/namespaces-single.yaml            single-cluster: release-app-a, release-app-b
  setup/rollouts-notifications-single.yaml  single-cluster: /rollouts/<namespace>
```

These were copied (not moved) from `examples/standin/` and `examples/topologies/`, which the
stand-in's own unit tests and the M2 live test still use. Differences: the template gives each
account its own namespace variable (`namespaceA`, `namespaceB`; the stand-in offers them from
`kube.targets[].namespace`), the Rollout has a 15 s timed pause, a readiness probe and a 2 s
termination grace period (python as PID 1 ignores SIGTERM, which would make every reset wait
30 s for the old pods), and the webhook-stage failure injection answers 400.

**Single-cluster mode.** Both Spinnaker accounts and both of the stand-in's contexts point at
the one cluster. Two accounts applying the same objects into one namespace would collide (the
golden capture saw `AlreadyExists` races), so the template's `namespaceOverride` uses
`namespaceA`/`namespaceB`, which the single-cluster stand-in config sets to `release-app-a`
and `release-app-b` (`setup/namespaces-single.yaml` creates them). The manifest itself keeps
`namespace: release-app`; `namespaceOverride` replaces it everywhere, including
`artifact.spinnaker.io/location`. Notifications cannot name a cluster (there is one), so the
single-cluster ConfigMap posts to `/rollouts/{{.rollout.metadata.namespace}}` (the template's
`path` is appended to the service URL) and the stand-in's targets are named by namespace
(`cluster: release-app-a`).

## Running it

```bash
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference.py          # three clusters
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference_single.py   # single cluster
```

Each module brings up its environment (`m8-ref`, `m8-solo`), runs, and deletes it.
`MOCKYARD_M8_KEEP=1` attaches to (or creates and keeps) the environment instead, for
iterating; `MOCKYARD_M8_ENV` / `MOCKYARD_M8_SOLO_ENV` choose its name. Measured numbers are
written to `.mockyard/m8-numbers/<env>.json`.

| Test | Asserts |
|---|---|
| `test_environment_healthy_with_spinnaker_accounts` | `status` healthy; `emulator spinnaker` and one reachable `spinnaker account` check per account; generated `accounts.yaml`; the stand-in's contexts ok |
| `test_first_release_three_times_with_reset` | three times, with `yard.reset()` before each: the baseline (no Rollout in either target, empty ledger, GHES `main` at the seed SHA and no PRs, no releases at the stand-in, no execution/applied/echo/PR/delivery files in the new epoch's state tree, the previous epoch under `state/history/epoch-<n>/`); then the whole chain: the `pull_request` delivery answered 202 by the stand-in, application/template/pipeline in Gate with the merge commit, the execution SUCCEEDED with every stage SUCCEEDED and the release id in its trigger, the webhook stage's call, both deploy stages' artifact at `/raw/<merge sha>/` and GHES's journal showing it served that path once per account, the ledger (four objects per account), Echo deliveries all 2xx, in both targets the Rollout, Services and VirtualService with Spinnaker's labels and annotations, Healthy, VirtualService 100/0, completed notifications per cluster (none unmatched), the release `rolled_out`, the PR comment through the API and in `state/ghes/repos/acme/release-app/pulls/<n>.yaml` with its timeline, no undeclared image request in any cluster |
| `test_second_release_shows_a_canary_in_both_targets` | a pod-template change: the same chain, and in each target the probe (polled every 0.3 s, no sleeps) sees a canary ReplicaSet with weights 50/50, then Healthy at 100/0 on the new stable hash; step-completed notifications |
| `test_webhook_stage_failure_deploys_nothing` | failure injection (400): the webhook stage TERMINAL at once, both deploy stages NOT_STARTED, empty ledger, no Rollout anywhere, the release `failed` with the reason, the failure comment on the PR |
| `test_partial_failure_one_target_missing_namespace` | namespace `release-app` deleted in target-b only: deployB TERMINAL with exactly the recorded exception (`failures/deploy-namespace-missing`), the execution TERMINAL, deployA CANCELED (as recorded) yet its operation applied all four objects: the ledger lists them for target-a only, target-a's Rollout reaches Healthy, target-b has nothing; the release `failed` naming deployB |
| `test_unexpected_kube_context_name_fails_clearly` | the stand-in reconfigured to context `prod-b`: `/healthz` and the release both say `kube context 'prod-b' not found in kubeconfig /etc/standin/kube/config (contexts: target-a, target-b)` |
| `test_no_undeclared_image_and_teardown` | no undeclared image request at the registry proxy from any cluster (`undeclared_images()`), status healthy, nothing left after `down` |
| single: `test_first_release_single_cluster_three_times` | the first-release chain three times with resets, both accounts on one cluster in `release-app-a`/`-b` |
| single: `test_kubectl_deployer_versioning_override_failure_and_reset` | the `KubectlDeployer` through Gate: a multi-document text manifest (a versioned ConfigMap used by a Deployment through `envFrom` and a volume, an unversioned ConfigMap) with `namespaceOverride`: `app-config-v000` (label `moniker.spinnaker.io/sequence: "0"`, annotation `artifact.spinnaker.io/version: v000`), both references rewritten, `plain-config` unversioned, live objects read back with uids; unchanged redeploy reuses `v000`; changed redeploy creates `v001` and rewrites the references, `v000` stays; a missing namespace fails with the recorded exception, byte for byte; `yard.reset()` deletes all four ledger objects and keeps the namespace it did not create |

### Running it by hand

```bash
uv run mockyard up -f examples/reference/mockyard.yaml --workspace .
```

then, in Python (the `yard` API works without pytest; `up=False` attaches):

```python
from pathlib import Path
from mockyard.testing import Yard, YardSession
from mockyard.testing.backend import ClusterBackend

backend = ClusterBackend(Path("examples/reference/mockyard.yaml"), workspace=Path("."), up=False)
yard = Yard(YardSession(backend.start()), "by-hand")
yard.begin()                                   # reset to baseline
gh = yard.github
gh.create_branch("acme/release-app", "demo")
gh.commit("acme/release-app", {"README.md": "# demo\n"}, branch="demo", message="Demo")
pr = gh.open_pr("acme/release-app", head="demo", title="Demo release")
gh.merge_pr("acme/release-app", pr["number"])
print(yard.app.json("GET", "/releases"))       # the stand-in's view, repeat until rolled_out
backend.stop()
```

### What to look at in the state folder while it runs

`.mockyard/<env>/share/state/` (written by the emulators, read on the host through the mount):

| Path | Shows |
|---|---|
| `events.jsonl` | the single ordered journal of the epoch: `ghes.pull_request.*`, `ghes.webhook.delivery`, `ghes.raw.request` (the manifest fetched at the merge commit), `spinnaker.execution.*`, `spinnaker.applied` / `.deleted`, `spinnaker.echo.delivery`, ... |
| `ghes/repos/acme/release-app/pulls/<n>.yaml` | the PR with its conversation (the stand-in's comment as `release-bot[bot]`), timeline (`opened`, `merged`, `commented`) and its webhook deliveries |
| `ghes/deliveries/<n>-<event>.yaml` | every App webhook delivery (`push`, `pull_request`) with headers and the stand-in's answer (202 for the merged PR) |
| `spinnaker/executions/<id>.yaml` | status and stage table first, then the Orca-shaped execution JSON (updated while it runs) |
| `spinnaker/applied/<account>/<namespace>/<kind>/<name>.yaml` | the ledger: what was applied where, by which execution and stage (what reset deletes) |
| `spinnaker/echo/<n>-<type>.yaml` | every Echo delivery attempt to the stand-in |
| `spinnaker/accounts.yaml` | the accounts as the emulator loaded them |
| `history/epoch-<n>/` | the previous test's tree, moved there by the reset |

In the clusters: `mockyard kubectl ... target-a -- get rollout,rs,vs -n release-app -w`.

## Measured numbers

Podman 5 on an arm64 Mac (applehv VM, 10 GiB, 5 CPUs), modern profile (Kind 0.31, Kubernetes
1.31.14), timing scale 0.2.

Two fresh runs of each module (2026-11-13), from `.mockyard/m8-numbers/`; the bring-up, `down`
and disk rows are from `up` and `down` runs on 2026-11-14 (three runs of `up`, two for disk; conditions in
docs/performance.md, "Method"), with the packaged lock files and every image in the host
cache:

| | Three clusters (`m8-ref`) | Single cluster (`m8-solo`) |
|---|---|---|
| Bring-up (`up`, images in the host cache) | 63.0 s, 60.2 s, 59.9 s | 56.3 s, 53.9 s, 55.8 s |
| `yard.reset()` (Spinnaker deletes 8 objects and waits, GHES, mocks, epoch, app reset x2 with 2 s quiet) | 2.3-2.8 s | 2.3-2.7 s |
| First release: merge -> `rolled_out` (stand-in) | 17 s on the first run of a session, then 8-10 s | 13-16 s first, then 8-11 s |
| Pipeline execution (start -> end, timing scale 0.2) | 5.2-5.3 s | 5.2-5.3 s |
| Second release with the canary (15 s pause) | 21 s | |
| Webhook-stage failure: merge -> `failed` | 2-3 s | |
| `down` (`--purge`) | 1.5-1.6 s | 1.3 s |
| VM memory used: idle -> peak | 1.1-1.4 GB -> 4.3-4.4 GB | 1.2-1.4 GB -> 2.8 GB |
| VM disk used by the environment (free before minus minimum free, `up` to healthy) | 3773, 3779 MiB | 1829, 1830 MiB |

The first release of a session is slower because the stand-in creates the Spinnaker
application and the template; later releases (after a reset) only re-create the template.

**Disk.** Pulled images keep no layer blobs (Kind's `discard_unpacked_layers`), and `up`
discards the node image's own layer blobs once (docs/topology.md, "Pulls and the `images`
check"). The emulator image was the biggest single item: 1.1 GB unpacked, because its
base was `python:3.12-bookworm` (compilers, headers, perl, mercurial) chosen for `git` and
`git-http-backend`. It is now `python:3.12-slim-bookworm` plus the server-side part of a pinned
Debian `git` package (docs/fetch.md): 243 MB unpacked, 69 MiB compressed (docs/performance.md
has the new numbers).

## Legacy and mixed versions

The same files run on the legacy profile (Kubernetes 1.21.14, Argo Rollouts 1.4.1, Istio
1.10.6) and on mixed topologies, with the same tests (imported unchanged by the legacy
modules):

| Topology | Test module | Environment |
|---|---|---|
| `mockyard-legacy.yaml` (3 legacy clusters) | `tests/live/test_live_legacy_reference.py` | `m10-ref` |
| `mockyard-legacy-single.yaml` (1 legacy cluster) | `tests/live/test_live_legacy_reference_single.py` | `m10-solo` |
| `mockyard-mixed.yaml` (modern hub and `target-a`, legacy `target-b`) and `mockyard-mixed-legacy-hub.yaml` | `tests/live/test_live_mixed.py` | `m10-mixed`, `m10-mixed-lh` |

Nothing in the scenario changes between versions: the manifest's VirtualService is
`networking.istio.io/v1beta1` (Istio 1.10 serves no `v1`), the notification ConfigMap works on
Rollouts 1.4.1, and the deploy failure on a missing namespace has the recorded text on 1.21
too. On arm64 the legacy targets' ingress gateway is a placeholder (VirtualService weights are
real; ingress traffic is not proxied). Measured numbers and the differences a test author must
know: [docs/legacy.md](legacy.md).

## HTTPS variant

The application calls its dependencies over `https://` as written, and nothing is configured
per mock: `mockyard-single-https.yaml`, `mockyard-https.yaml` (three clusters) and
`mockyard-legacy-single-https.yaml` are the reference topologies plus

* `mounts.mocks: mocks` with one project mock, `release-audit`, that claims
  `audit.vendor.test` (by hostname only, like any plain-HTTP mock); the three-cluster one
  also lists it in `emulators.expose_to_targets`, so the targets' alias Services carry 443;
* `standin/standin{,-single}-https.yaml`: `github.api_url: https://ghes.acme.test/api/v3`
  and `notify_url: https://audit.vendor.test/v1/releases` (the stand-in reports each
  finished release there; docs/standin.md);
* `k8s/standin-https.yaml`: `k8s/standin.yaml` plus a volume from ConfigMap `mockyard-ca` at
  `/etc/mockyard-ca` and `SSL_CERT_FILE=/etc/mockyard-ca/ca-bundle.pem` (docs/tls.md,
  "In a cluster").

Spinnaker still fetches the manifest from `http://ghes.acme.test` (`github.web_url`), and GHES
still delivers its webhook to the stand-in over plain HTTP: what changes is the application's
own outbound traffic. `tests/live/test_live_reference_https.py` (lanes `single`, `three`,
`legacy-single`; environments `tlsp3-solo`, `tlsp3-ref`, `tlsp3-legacy-solo`; select with
`-k`) asserts that `up` verified `tls:<name>:443` with the CA in every cluster and that
ConfigMap `mockyard-ca` holds the CA, runs one release to `rolled_out`, and checks that the
mock recorded `POST /v1/releases` with scheme `https` and SNI `audit.vendor.test`, that
GHES served the stand-in's token calls over `https`, and that no TLS handshake failure was
journalled. It then makes the same call from the stand-in's pod without `SSL_CERT_FILE`:
Python fails with `CERTIFICATE_VERIFY_FAILED` and the mock lists one TLS failure, `the client
does not trust the environment CA`.

```bash
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference_https.py -k "single and not legacy"
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference_https.py -k three
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference_https.py -k legacy
```

## Adapting it to a real application

The stand-in is a placeholder for your release backend. To run your application instead:

1. **Image.** Add your image to `images:`: a published one as `{ref: ..., roles: [hub]}`
   (fetched into the cache and locked), one you build as a local image
   (`{ref: ..., local: <name you build>, roles: [hub]}`, docs/workflows/local-image.md).
2. **Deployment.** Replace `k8s/standin.yaml` and the `standin-config` ConfigMap in `hub_setup`
   with your manifests (rendered with `${...}` variables: `${ghes.api_url}`,
   `${emulators.image}`, ...; ConfigMaps built from files are not rendered). Mount the
   `kubeconfigs` Secret where your application expects its kubeconfig and keep the context
   names it uses (`contexts:`).
3. **Endpoints.** Point your application at the emulators' in-hub names: GHES at its
   enterprise hostname (`http://ghes.acme.test/api/v3`, set in `config/ghes.yaml`), Gate at
   `http://gate`. Point the GHES App's webhook (`config/ghes.yaml`) and Echo (`echo.yaml`) at
   your Services, and the notification ConfigMap (`setup/rollouts-notifications.yaml`, your
   own) at an `expose:` entry for your notification receiver.
4. **Pipelines.** Your templates and pipelines either come from your application through Gate
   (as the stand-in does) or as seeds (`config/spinnaker/templates/`, `pipelines/`). Check
   them with `mockyard spinnaker check <template.json>`: unsupported stages or expressions are
   refused up front, and a Python stage plugin (docs/spinnaker.md) is the escape hatch.
5. **Accounts.** Map your Spinnaker account names to clusters in `spinnaker.accounts`.
6. **`app:`.** Name your Service, health path and (if you have one) a reset endpoint that
   clears the application's state; `yard.reset()` calls it twice around a quiet period, so it
   must be idempotent. Without one, give every test unique data (`yard.unique_name`).
7. **Tests.** Copy the chain assertions from `tests/live/test_live_reference.py` that apply to
   your flow; `yard.github`, `yard.spinnaker`, `yard.app`, `yard.cluster(name).rollout(...)`
   and `yard.state` are the building blocks. Internal systems your application calls become
   project mocks (`mounts.mocks`, docs/mocks.md).
