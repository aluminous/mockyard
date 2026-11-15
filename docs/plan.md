<!-- mockyard-docs: internal -->
# Mockyard: mock-first rewrite of the CI/CD test harness

> **Planning document, kept for context.** This is the plan the project started from, with
> names and locations of private material removed. It is not user documentation and was not
> kept in step with the code: where it differs from the other pages in `docs/`, those are right.

## Context

The previous harness (a private repository) runs one Kind cluster with Argo Rollouts, Istio, Jenkins,
Gitea, WireMock and a real seven-JVM Spinnaker slice (~6 GiB node, amd64-only images, 12-minute
pipeline runs under emulation). Spinnaker's and Gitea's own behaviour is not what the tests are
about, they make the harness heavy, and Gitea is not GHES-compatible.

The rewrite keeps real what is under test (Kubernetes, Argo Rollouts, Istio, Jenkins) and replaces
the rest with Python emulators we own, in a **new repository** (package `mockyard`,
CLI `mockyard`, pytest fixture `yard`). It adds multi-cluster topology (multi-cluster is a common
source of bugs in the API under test) and makes it easy for a developer or agent to add a mock of an
internal system ("analyze my-app and app-it-calls and add a mock") with fast validation.

The old repo is not modified, except for a one-time golden capture done in a separate git worktree
(its uncommitted bundle work stays untouched).

## Fixed decisions (from the brainstorm)

- **Real:** Kind, Argo Rollouts, Istio (pristine: no harness plumbing in the mesh), Jenkins.
- **Emulated:** Spinnaker (Gate API, v2 pipeline templates, stage subset, Echo REST events),
  GHES 3.16 (REST + git, no GraphQL), project mocks (Python; WireMock dropped).
- **Topology:** hub cluster (API under test, Jenkins, emulators) + two target clusters (Rollouts +
  Istio each). Same-version multi-cluster first; mixed versions a bonus; single-cluster mode for a
  fast loop. Hub reads target Kubernetes APIs with a cluster-admin kubeconfig whose context names are
  configurable; target Rollouts notifications call the API in the hub. The notification ConfigMap is
  the owner's and is applied per target with the hub address substituted.
- **State as files:** host folder mounted into Kind; `config/` written from outside, `state/` written
  only by the emulators. No web console in v1.
- **Corporate network:** TLS-intercepting middlebox, friendlier to curl. Hermetic runtime, host-side
  fetcher with pinned digests, nodes never pull. Airgap and the legacy profile (K8s 1.21 / Istio 1.10)
  stay hard requirements.
- **Fidelity source:** one-time capture from the old real-Spinnaker stack; real lane itself deferred.
- **TLS between components:** plain HTTP in v1; TLS layer is a scoped follow-up.
- **Acceptance app:** a small stand-in service in the new repo that follows the owner's API flow.

## Architecture

### Topology and cluster layer
- `mockyard.yaml` declares clusters (each naming a version profile: Kind, node image, Istio,
  Rollouts), roles, Spinnaker account -> cluster mapping, the app kubeconfig Secret and its context
  names, per-target setup manifests (templated with hub addresses), hub services exposed to targets
  (fixed NodePorts), images to preload, and mocks.
- Per-cluster kubeconfig files, distinct pod/service subnets, pre-created runtime network, clusters
  created in parallel. Cross-cluster names use the runtime's DNS names (`<cluster>-control-plane`,
  already in the API-server certificate); CoreDNS host entries are the fallback if the PoC fails
  under Podman.
- `mockyard up` outlives pytest (environment registry file under `.mockyard/<env>/`); pytest either
  attaches to a running environment or creates its own.

### Emulator pod (hub)
- One image, one Pod, four containers with separate entrypoints: `control` (admin API, journal with
  a monotonic sequence number, file projector, config reconcile), `ghes`, `spinnaker`, `mocks`.
  Only `mocks` hot-reloads; mock code never shares a process with cluster credentials.
- The same code runs as one local process with no cluster (`mockyard serve all`) for unit tests and
  agent iteration.
- The harness wheel is baked into the image (tagged by version + dependency hash); only the consumer
  repo's `mocks/` folder is dynamic.

### State contract
- Interface is the directory layout, not the transport. Two transports pass the same contract test:
  **mount** (default on dev machines) and **sync over the admin API** (for lanes where a mount does
  not work, likely DinD CI). `doctor` picks with a sentinel-file probe.
- Truth lives in memory plus a pod-local append-only journal; a write-behind projector writes files
  off the request path (temp file + rename, ~200 ms debounce, stable key order).
- Layout: `state/events.jsonl` (single ordered timeline); one YAML file per entity, e.g.
  `ghes/repos/<org>/<repo>/pulls/<n>.yaml`, `ghes/deliveries/<seq>-<event>.yaml`,
  `spinnaker/executions/<id>.yaml`, `mocks/<name>/unmatched/<seq>.yaml`,
  `clusters/<name>/rollouts/...`; `state/config-status.yaml` reports what config was applied or
  rejected; `state/.watermark` holds the last projected sequence number.
- Tests assert through the admin API (strongly consistent); file readers can wait on the watermark.
  Secrets and Authorization headers are redacted by default.

### GHES 3.16 emulator
- REST under `/api/v3`: meta/rate-limit, repos, branches, commits, contents, git refs, PR CRUD,
  issue comments on PRs, App endpoints (JWT -> installation tokens; org- and enterprise-owned apps).
  Unimplemented operations return 501 and are listed in a coverage report.
- Git smart HTTP by an async CGI bridge to the real `git http-backend` over bare repos on pod-local
  disk; push detection through a `post-receive` hook; REST reads/writes via git plumbing.
- Auth accepts anything by default but still issues a 401 challenge on push so the pusher is known;
  optional strict mode verifies JWT signatures.
- App webhooks with real headers and HMAC, immutable delivery log, redelivery.
- Every response and webhook payload is validated in tests against GitHub's published GHES 3.16
  OpenAPI description; real `git` and `gh api` clients are part of the test matrix.

### Spinnaker emulator
- Gate-shaped API: template CRUD, pipeline save (template instances), trigger, execution get/list,
  cancel. Accounts are kubeconfigs per target cluster.
- Template planner (template + instance merge, `templateVariables`), a hand-written SpEL-subset
  parser/evaluator sized to the real template's expression corpus, with Orca's leave-on-failure
  semantics and Java-style string formatting.
- Compatibility report at template load: expressions/stages the emulator cannot handle are refused;
  ones real Orca would fail at runtime are emulated as failures.
- DAG executor producing Orca-shaped execution JSON; stage plugins in Python with real side effects.
  v1 stages: `webhook` (synchronous) and `deployManifest` (`github/file` artifact fetched from the
  GHES emulator over HTTP, then `http/file`). Custom stage plugins and per-pipeline Python overrides
  are the escape hatch.
- Echo-shaped REST events emitted from the same state machine.
- `FIDELITY.md` ledger: every emulated behaviour cites a golden capture, an upstream source file, or
  is tagged `assumed`. No behaviour is added without an entry.

### Mock runtime and project mocks
- A mock is a folder in the consumer repo: `mock.py` (any ASGI app; a thin helper gives routes,
  state, journal, faults), optional declarative stubs, `mock.yaml` (hostnames, provenance: client
  call sites, upstream source paths + hashes, optional OpenAPI), self-tests.
- Test-side API keeps the old semantics: `expect` / `wait` / `verify`, exact call counts with
  baseline, unmatched-request failure, pass-through proxy with intercepts.
- CLI with `--json`: `mock new | check | run | calls | coverage`. Validation layers: call-site ->
  route coverage, OpenAPI checks when a spec exists, stale-source warnings, strict unmatched
  failures that print a ready-to-paste stub.
- Ships an agent skill / doc for the "analyze A and B, add a mock" workflow; `mock check` must run
  with no cluster in seconds.

### Images, fetcher, corporate network
- `ImageSource` interface with backends `runtime` (host pull + save + `kind load`; first),
  `curl-oci` (own small registry client on curl with the OS trust store, content-addressed cache),
  optional `crane`. `curl-oci` becomes default only if its PoC pulls every pinned image through the
  middlebox.
- Everything is side-loaded by tag; a `Pulling` event in any cluster is reported as a violation.
- Egress report layered: CoreDNS query log (names) + node packet-filter counters as backstop.
- `doctor` detects TLS interception, exports the CA, checks inotify limits and memory.
- Offline bundle = export of the fetcher cache plus the lock of pinned digests.

### Test API and isolation
- `yard` fixture: `yard.github`, `yard.spinnaker`, `yard.mocks`, `yard.jenkins`,
  `yard.cluster(name).rollout(...)` / `.resources`, `yard.app`, `yard.state`, `yard.wait_until`.
- Tests are serialized per environment and reset to baseline between tests: every component
  implements `reset()`, targets are cleaned from the Spinnaker emulator's ledger of applied objects
  (no harness labels on objects), then a quiescence wait and an epoch bump carried by every journal
  entry. Diagnostics are multi-cluster and keyed by epoch.

## Repository layout (`src/mockyard/`)

| Package | Contents |
|---|---|
| `core/` | command runner, errors, naming, readiness, redaction |
| `fetch/` | fetcher, cache, OCI client/layout, image sources, lock, bundle |
| `cluster/` | topology + profiles (pydantic), kind, network, kubectl, kubeconfig, dns, expose, egress, preload, mounts |
| `components/` | graph, rollouts, istio, native_pilot, jenkins, emulator pod, app under test |
| `runtime/` | ASGI host dispatch, journal, projector, admin API, epoch/reset, transports |
| `ghes/` | REST routes, auth, git CGI bridge, hooks, repo plumbing, webhooks, OpenAPI validation, seed |
| `spinnaker/` | gate, templates, `spel/`, executor, model, `stages/`, artifacts, accounts, echo, compat report |
| `mocks/` | runtime, helper, matching, expect, proxy, manifest, check, CLI |
| `testing/` | pytest plugin, environment attach, facades, diagnostics |
| `cli/` | up, down, status, doctor, fetch, bundle, mock, state, expose |

Also: `profiles/`, `vendor/` (pinned upstream Argo Rollouts manifests and Istio charts), `examples/standin-api/`,
`fixtures/spinnaker/1.25.4/` (goldens), `pocs/`, `docs/` (engineering notes, FIDELITY.md, agent guide).

## Relationship to the old repo: reference only

No source is carried over; Mockyard is written fresh and designed for multi-cluster from the start.
The previous harness is consulted only when information is needed:

- **Pinned versions and digests:** `profiles/modern.yaml`, `profiles/legacy.yaml`,
  `images/jenkins/plugins.txt` (which upstream artifacts to fetch; the artifacts themselves come
  from upstream through the fetcher).
- **Hard-won quirks:** `docs/engineering-notes.md` (legacy Kind/Podman constraints, Istio 1.10 arm64
  pilot shim, Helm value differences between Istio 1.10 and 1.25, Jenkins plugin closure, Rollouts
  scale-down annotation names, deploy success vs Rollout health). Relevant ones are restated in
  Mockyard's own notes as they are re-verified.
- **Behaviour to match:** mock expectation semantics in `wiremock.py` (baseline counts, host
  matching, redaction) and execution status handling in `spinnaker.py`.
- **Golden capture:** the old stack is run once (M0 item 8) to record real Spinnaker output.

## Milestones

| # | Scope | Acceptance check |
|---|---|---|
| M0 | Repo scaffold; PoCs; golden capture | Each PoC script in `pocs/` exits 0 with its finding written to `docs/engineering-notes.md`; goldens committed; `FIDELITY.md` started |
| M1 | Cluster layer: topology file, `up/down/status/doctor`, 3 clusters, Rollouts + Istio on targets, app kubeconfig Secret, target setup manifests, `runtime` image source | `mockyard up` then `status`: a hub pod reaches both target API servers with the generated kubeconfig; a target pod reaches a hub NodePort; passes on modern and as a 3-cluster legacy smoke |
| M2 | Walking skeleton: stub emulators (~200 lines each), stand-in API, `yard` fixture | One pytest: push -> webhook -> stand-in API -> trigger -> deploy to 2 accounts -> Rollout Healthy in both targets -> Rollouts notification recorded in the hub |
| M3 | Runtime and state: journal, projector, admin API, epoch reset, both transports, attach mode | Contract test passes over mount and over sync; reset leaves both targets at baseline; state files match the admin API at the watermark |
| M4 | Mock runtime, CLI, agent guide/skill | `mock check --json` passes with no cluster in seconds; expect/verify/unmatched/proxy parity tests pass; a scripted "add a mock" walkthrough succeeds from the guide alone |
| M5 | GHES emulator | Implemented routes validate against the GHES 3.16 OpenAPI; real `git` (clone, shallow, large push, reject, delete) and `gh api` pass; App token + webhook delivery tests pass |
| M6 | Spinnaker emulator | The placeholder template loads with a clean compatibility report; execution JSON and Echo events match goldens modulo ids/timestamps; expression corpus passes |
| M7 | Jenkins port | A job per branch created through the Jenkins API clones from the GHES emulator and runs a Jenkinsfile with a shared library green |
| M8 | Reference scenario with real emulators; single-cluster mode; user docs | Full scenario green three times in a row with reset between runs, on 3 clusters and in single-cluster mode; memory and timings recorded |
| M9 | Offline and hermetic: `curl-oci`, bundle, egress report, CA doctor | M8 passes from a bundle with network disabled; a deliberate egress attempt appears in the report |
| M10 | Legacy full and mixed versions | M8 on the legacy profile; one mixed modern/legacy topology attempted and the result documented |

**M0 PoC items** (cluster PoCs run one at a time; memory is the limit):
1. Three clusters in parallel on modern and on legacy: time, peak memory, inotify limits, pre-created network, subnets, per-cluster kubeconfig.
2. Host mount in both directions on Podman/macOS, and under DinD; decides the default transport per lane.
3. Reachability by runtime DNS name in both directions (hub pod -> target API with a service-account token; target pod -> hub NodePort).
4. Rollouts notification webhook from a target to a hub sink, on Rollouts 1.8 and 1.4.
5. `curl-oci` pull + load of every pinned image (verified locally; can be re-run on the corporate network later).
6. Egress observation: CoreDNS query log, packet counters, and the internal-network variant.
7. Deriving images by appending a layer without a container build (Python base + wheel; Jenkins + plugins).
8. **Golden capture** in a worktree of the old repo (branch `golden-capture`): enable Echo and pipeline
   templates, run a v2-template pipeline with webhook + deployManifest to two accounts, record Gate
   request/response shapes, success and failure execution JSON, Echo events, applied-manifest
   labels/annotations, and an expression corpus.

**Ordering:** M1 alongside the pure-Python parts of M3 and the SpEL parser. After M2 + M3 freeze the
runtime interfaces, M4-M7 run in parallel. Fetcher work for M9 can start after M0.

## Placeholder assumptions (replaceable later)

Nothing waits on input from the maintainer. Each unknown gets a minimal reasonable value, kept in fixture or
config files (not code) and listed in `docs/assumptions.md` so real values can be swapped in later.

| Unknown | Placeholder |
|---|---|
| Spinnaker version | 1.25.4 (what the golden capture runs) |
| Pipeline template | Our own minimal v2 template: variables for repo, ref, manifest path, callback URL and the two accounts; stages `webhook` -> two `deployManifest` stages (one per account) that both depend on the webhook |
| Manifest artifact type | `github/file` from the GHES emulator; `http/file` also supported |
| Manifest repo layout | One repo, `manifests/rollout.yaml` holding a Rollout, Services and a VirtualService in a fixed namespace |
| Kube context names | `target-a`, `target-b` (set in `mockyard.yaml`) |
| Git transport | Smart HTTP only |
| GHES endpoints | The subset listed under "GHES 3.16 emulator" |
| App webhook events | `push`, `pull_request`, `issue_comment` |
| Echo config | One REST endpoint, unwrapped, pipeline and stage events; shape from the golden capture |
| Gate authentication | None; headers recorded |
| Webhook stage | Synchronous JSON POST to the stand-in API; 2xx is success |
| Rollouts notifications | Minimal ConfigMap: one webhook service, triggers for step completed, completed and aborted |
| Jenkins | 2.426.1 with the old pinned plugin set; one pipeline job per branch cloning anonymously over git; a scripted Jenkinsfile plus one shared library |
| Middlebox | Assumed absent locally; the fetch PoC script is written so it can be re-run on the corporate network later |

## How the work will be run

- A new local repository; no GitHub remote until asked.
- Implementation by Opus subagents per milestone slice; the main session writes briefs, reviews
  diffs, runs acceptance checks and commits.
- Each milestone ends with its acceptance check run by the main session and results recorded.

## Verification

- `uv run pytest` : fast suite, no cluster (emulators in-process, OpenAPI validation, SpEL corpus,
  mock parity, real `git` client tests).
- `MOCKYARD_LIVE=1 uv run pytest -m live` : cluster suites (M1 connectivity, M2 skeleton, M8 scenario).
- `uv run mockyard doctor` and `uv run mockyard up && uv run mockyard status` on Podman/macOS; CI
  lane on amd64 Docker.
- Manual check of the state folder during an interactive run: open a PR with `gh api`, watch
  `state/ghes/.../pulls/1.yaml`, the delivery file, the execution file and both targets' rollout files change.

## Deferred (not in this plan)

TLS between components (harness CA), manual judgment, `bakeManifest`/Kustomize, `patchManifest`,
notification fault proxy, web console, porting the real-Spinnaker lane, GitHub Branch Source plugin
compatibility, SSH git, Istio-based traffic interception.
