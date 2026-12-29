<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/mockyard-logo-dark.svg">
    <img src="docs/images/mockyard-logo-light.svg" alt="Mockyard" width="420">
  </picture>
</h1>

Mockyard is a mock-first, multi-cluster test environment for CI/CD systems. It runs the real
versions of what your release flow exercises and replaces the heavy external systems with small
Python emulators you can read, reset and inspect.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/stack-dark.svg">
    <img src="docs/images/stack-light.svg" alt="The Mockyard stack, top to bottom. Yours: your application and tests. Emulated: Spinnaker, GitHub Enterprise, project mocks. Real: Jenkins, Argo Rollouts, Istio. Clusters: a hub and targets on Kind. Built in: HTTPS, images, egress, state. Host: Podman or Docker." width="800">
  </picture>
</p>

- The Spinnaker emulator runs v2 pipeline templates with `webhook` and `deployManifest` stages;
  `deployManifest` runs real `kubectl` against your clusters. The GitHub emulator follows
  Enterprise Server 3.16. Every emulated behaviour is backed by a recording of the real system or
  marked as assumed ([docs/FIDELITY.md](docs/FIDELITY.md)).
- Project mocks are checked in seconds without a cluster ([docs/mocks.md](docs/mocks.md)).
- HTTPS works as written. A claimed hostname answers `https://` too. The application trusts the
  environment CA through ConfigMap `mockyard-ca` in a cluster, or through `mockyard serve exec`
  on the laptop ([docs/tls.md](docs/tls.md)).
- The dev bridge (`mockyard dev`) runs one workload on your laptop, under your debugger, with its
  pod's environment and network view, and sends the cluster's calls to it
  ([docs/dev-bridge.md](docs/dev-bridge.md)).
- You declare the topology in one `mockyard.yaml`, with separate hub and target
  [Kind](https://kind.sigs.k8s.io/) clusters or a single cluster for a fast loop
  ([docs/topology.md](docs/topology.md)).
- There are two platform generations, `modern` (Kubernetes 1.31, Argo Rollouts 1.8.3, Istio
  1.25.5) and `legacy` (Kubernetes 1.21, Rollouts 1.4.1, Istio 1.10.6). You choose one per
  cluster and can mix them in one environment ([docs/legacy.md](docs/legacy.md)).
- Every emulator projects its state to YAML under
  `.mockyard/<env>/share/state/` while it runs. Tests assert through the `yard` pytest fixture.
- Environments are hermetic. Nodes pull only from a read-only registry proxy, which serves the
  pinned images and your own `podman build` images with no load step, and refuses any other.
  Mockyard reports every attempt from inside a cluster to reach the outside, or blocks it with
  `egress: {mode: block}`. An environment can come up with no network at all from a bundle
  (`mockyard up --bundle env.bundle.tar`, [docs/offline.md](docs/offline.md)).

## Requirements

- macOS (arm64) or Linux, with Podman (rootful machine on macOS, 10 GiB memory recommended) or
  Docker. Mockyard downloads Kind and verifies its checksum. The legacy profile needs
  rootful Podman or Docker. On arm64 its istiod runs a published arm64 Istio 1.10 pilot image,
  pinned by digest and pulled like every other image, and its ingress gateway is a placeholder
  ([docs/legacy.md](docs/legacy.md)).
- `kubectl`, `helm`, `git`, `curl` and [`uv`](https://docs.astral.sh/uv/) on `PATH`. These are
  host prerequisites. Offline bundles carry everything else.
- Disk: the three-cluster reference environment needs about 3.7 GB in the container VM (one
  cluster about 1.6 GB), plus the image cache under `.tools/`.
- `uv run mockyard doctor -f <topology>` checks the machine (runtime, memory, inotify limits,
  the workspace being visible inside the Podman VM, kubectl/helm, curl and TLS interception,
  the hosts to allowlist).

## Quickstart: the reference scenario

```bash
uv sync --extra dev
# --workspace .: keep .mockyard/ (environment) and .tools/ (caches) in the repository root
uv run mockyard up -f examples/reference/mockyard.yaml --workspace .      # ~2 min
uv run mockyard status -f examples/reference/mockyard.yaml --workspace .  # wiring, accounts
uv run mockyard status -f examples/reference/mockyard.yaml --workspace . --timings  # last up
```

`up`, `wire` and `down` end with a short timing summary. `--timings` prints every phase per
cluster ([docs/performance.md](docs/performance.md)).

To release something, open and merge a pull request in the GHES emulator. The short Python script
in [docs/reference-scenario.md](docs/reference-scenario.md#running-it-by-hand) does it through
the `yard` API. The stand-in release API, which is the application under test, receives the
webhook, then creates and triggers a Spinnaker pipeline. The pipeline deploys an Argo Rollout to
both targets. The stand-in comments on the pull request when both Rollouts are Healthy. Watch it
happen in the state folder:

```bash
ls .mockyard/reference/share/state/                # ghes/, spinnaker/, events.jsonl, ...
cat .mockyard/reference/share/state/spinnaker/executions/*.yaml
uv run mockyard kubectl -f examples/reference/mockyard.yaml --workspace . target-a -- \
    get rollouts -n release-app
uv run mockyard down -f examples/reference/mockyard.yaml --workspace .
```

These tests run the same scenario, the first with three clusters and the second in
single-cluster mode:

```bash
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference.py
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_reference_single.py
```

The legacy and mixed-version variants are `examples/reference/mockyard-legacy.yaml`,
`mockyard-legacy-single.yaml`, `mockyard-mixed.yaml` (modern hub, one modern and one legacy
target) and `mockyard-mixed-legacy-hub.yaml`. Their tests are
`tests/live/test_live_legacy_reference.py`, `test_live_legacy_reference_single.py` and
`test_live_mixed.py`.

[docs/reference-scenario.md](docs/reference-scenario.md) walks through the topology, the
configuration, what the tests assert, the measured numbers, and how to replace the stand-in
with your own application.

## Documentation

| Topic | Document |
|---|---|
| Workflows (start here; also `mockyard docs`) | [docs/workflows/start-here.md](docs/workflows/start-here.md) |
| The agent skill, `mockyard docs`, `mockyard skill install` | [docs/skill.md](docs/skill.md) |
| The reference scenario, end to end | [docs/reference-scenario.md](docs/reference-scenario.md) |
| Topology file, clusters, images, wiring, Spinnaker accounts | [docs/topology.md](docs/topology.md) |
| The legacy lane (Kubernetes 1.21, Istio 1.10) and mixed versions | [docs/legacy.md](docs/legacy.md) |
| Tests: the `yard` fixture, backends, reset order | [docs/testing.md](docs/testing.md) |
| Spinnaker emulator | [docs/spinnaker.md](docs/spinnaker.md), [expressions](docs/spinnaker-expressions.md) |
| GHES emulator | [docs/ghes.md](docs/ghes.md) |
| Project mocks (and the workflow) | [docs/mocks.md](docs/mocks.md), [docs/workflows/add-a-mock.md](docs/workflows/add-a-mock.md) |
| Running a workload on your laptop (`mockyard dev`) | [docs/dev-bridge.md](docs/dev-bridge.md), [docs/workflows/run-on-laptop.md](docs/workflows/run-on-laptop.md) |
| The emulator processes (`mockyard serve`) | [docs/serve.md](docs/serve.md) |
| HTTPS for mocks and emulators: the environment CA, trust files | [docs/tls.md](docs/tls.md) |
| State, journal, admin API | [docs/runtime.md](docs/runtime.md) |
| Jenkins in the hub | [docs/jenkins.md](docs/jenkins.md) |
| Stand-in release API | [docs/standin.md](docs/standin.md) |
| Fetching and bundling pinned artifacts | [docs/fetch.md](docs/fetch.md) |
| Where `up` and a test session spend their time; speed-up options | [docs/performance.md](docs/performance.md) |
| Offline bundles, `up --offline`, egress report and blocking | [docs/offline.md](docs/offline.md) |
| Fidelity ledger | [docs/FIDELITY.md](docs/FIDELITY.md) |
| The original plan (historical) | [docs/plan.md](docs/plan.md) |
| Proof-of-concept findings | [docs/poc-findings/](docs/poc-findings/) |

## Development

```bash
uv sync --extra dev
uv run pytest                      # unit suite, no cluster (about 5 min)
uv run ruff check .
uv run python scripts/sync_skill_docs.py   # after editing docs/: regenerates skills/mockyard/references/
MOCKYARD_LIVE=1 uv run pytest -m live tests/live/<module>.py    # one cluster suite at a time
```

Live suites create Kind clusters named `my-<env>-<cluster>` and delete them at the end. Run
one at a time, because they are memory- and disk-bound.
