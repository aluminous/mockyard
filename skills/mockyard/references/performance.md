# Performance: where `mockyard up` and a test session spend their time

Measured on the reference machine (macOS arm64, Podman 5 applehv VM with 5 CPUs and about
10 GiB, rootful), with the instrumentation described first: the `up` and `down` timings,
sizes and disk figures on 2026-11-14, the test loops on 2026-11-13. Every number below
comes from the recorded span trees (`.mockyard/<env>/timings/*.json`) or the sampling described
under "Method"; nothing was estimated except where a row says so. The speed-up options at the
end are ranked so the owner can choose; those marked done are implemented.

## Seeing it yourself

| Command | Shows |
|---|---|
| `mockyard up` / `wire` / `down` | a short summary at the end: total, the top phases with share, and for parallel phases the summed time across clusters and the slowest cluster |
| `... --timings` | the full tree: every phase per cluster (the registry proxy and its canary, each CoreDNS change with its restart and the wait for the old pods, each Helm release, each probe attempt, ...), with its start offset |
| `... --json` | the command's result plus `timings` (the whole tree) and `timings_file` |
| `mockyard status --timings [--json]` | the last `up` of the environment (no checks run) |
| `mockyard config push --timings` | the push and the reconcile |
| `.mockyard/<env>/timings/` | `<command>-<timestamp>.json`, `<command>-latest.json`, `latest.json` (written even when the command fails; `down --purge` writes nothing, the folder is deleted) |
| `pytest --mockyard-timings` (or `MOCKYARD_TIMINGS=1`) | a `mockyard` summary section: session setup, time to the first test body, resets (count, mean, max), test bodies, time inside `wait_*` helpers, fixture overhead |
| `yard.timings` | the same data in a test: `session_setup`, `to_first_body`, `resets` (each with control's own phases, the app's reset and its quiet period), `tests[<id>]`, `to_dict()`, `tree()` |

The recorder (`mockyard.core.timing`) costs about 2 µs per span (0.4 µs when nothing records);
an `up` records about 300 spans. The one extra command it adds is a `kubectl get pods` of the
emulator Pod after its rollout (about 0.1 s), to record when each container started.

## Method

* `up` "from nothing": no node containers, network or registry for the environment; warm
  fetch cache (`.tools/cache`), Kind binary in `.tools/bin`, the node image already tagged in
  Podman's store, and every image of the topology in the fetch cache. The nodes pull the
  images through the registry proxy when the first pod that needs one starts. The lock files
  in `examples/reference/` are used (`up` reads `<topology>.lock.yaml`); the emulator image is
  derived on every `up` and its inputs had changed since the lock was written, which logs a
  warning and costs nothing measurable. Each `up` was followed by `down --purge`, then the
  next `up`. Environments are named by the topologies (`reference`, `reference-solo`,
  `reference-legacy`, `reference-legacy-solo`); one at a time.
* Repetitions: three clusters 3, single cluster 3, legacy 2 each; the phase tables use the
  runs whose timing files were kept (run 1 and 2).
* Driver: the CLI (`mockyard up -f <topology> --workspace . --timings`, then `status
  --timings` and `down --purge`); the CLI adds about 0.35 s of interpreter start and imports
  (`mockyard status` of an absent environment takes 0.35-0.37 s) to the totals measured
  in-process before. Disk and memory: `podman machine ssh` sampling `df -m /var` and `free -m`
  every second; the disk figure is "free before minus minimum free".
* Date 2026-11-14. The host was not idle: an unrelated evaluation job (Python and CLI
  processes waiting on a hosted API; it does not use the container runtime) and an Android
  emulator ran during the measurements, load average 2.4-3.5 when sampled, on 10 host cores (the VM
  has 5). Neither was varied, so their effect on the numbers is not known.

## Totals

| Run | min | median | max |
|---|---|---|---|
| `up`, three clusters (`examples/reference/mockyard.yaml`), 3 runs | 59.9 s | 60.2 s | 63.0 s |
| `up`, single cluster (`mockyard-single.yaml`), 3 runs | 53.9 s | 55.8 s | 56.3 s |
| `up`, single cluster, legacy profile (`mockyard-legacy-single.yaml`), 2 runs | 65.1 s | | 68.4 s |
| `up`, three clusters, legacy profile (`mockyard-legacy.yaml`), 2 runs | 81.1 s | | 81.2 s |
| `up`, single cluster, offline from an imported bundle (see docs/offline.md), 2 runs | 60.1 s | | 61.3 s |
| `up`, single cluster, legacy profile, offline from an imported bundle, 2 runs | 71.6 s | | 73.3 s |
| `up` again on a healthy environment (no-op, with the lock; CLI), three clusters / single, 3 runs each | 3.5 s / 3.2 s | | 4.6 s / 3.3 s |
| `wire` (CLI), three clusters / single, 3 runs each | 2.6 s / 2.3 s | | |
| `config push` (in-process; unchanged config, reconcile through the API server proxy) | 0.04-0.05 s | | |
| `down` (`--purge`), three clusters / single | 1.5-1.6 s / 1.3 s | | |
| Cold cache, single cluster: `mockyard fetch` into an empty cache (660 MiB) | 57.8 s | | |
| then `up` from that cache (2 runs) | 59.3 s | | 60.5 s |

The run-to-run spread of the cluster totals is 2-4 s (modern) and up to 3.3 s (legacy single);
the legacy three-cluster runs are the slowest because of the node and CoreDNS waits (see the
breakdown). The offline `up` runs start in a fresh workspace, so the Kind binary is extracted
from the imported cache. A no-op `up` without a lock and `down` without `--purge` were not
measured.

### VM disk during `up`

"Free before minus minimum free" in the Podman VM (`df -m /var`, sampled every second from
before `up` until after `status`; 100 GiB disk, about 69 GiB free before). Pulled images keep
no layer blobs and `up` discards the node image's own once (docs/topology.md, "Pulls and the
`images` check"): 430 MB per modern node and 454 MB per legacy node; the blobs of the one baked
image not unpacked by then (Kind's `local-path-helper`, needed for PersistentVolumeClaims) are
kept, 2.9 MB and 2.7 MB per node.

| Environment | VM disk used (2 runs) | VM memory used (`free -m`), before -> peak |
|---|---|---|
| single cluster | 1829, 1830 MiB | 856 -> 2092 MiB |
| three clusters | 3773, 3779 MiB | 968-1205 -> 3857-3947 MiB |
| legacy single cluster | 1603, 1613 MiB | 1335-1374 -> 2504-2532 MiB |
| legacy three clusters | 4048, 3892 MiB | 1422-1439 -> 3878-3888 MiB |
| single cluster, offline from a bundle | 1789, 1814 MiB | 1108-1262 -> 2309-2389 MiB |
| legacy single cluster, offline from a bundle | 1596, 1605 MiB | 1016-1181 -> 2184-2290 MiB |

## Three clusters: breakdown (2 runs)

Wall time of each top-level phase, in order, run 1 / run 2 (63.0 s and 60.2 s in total);
"per cluster" values are the slowest and fastest cluster of the phase.

| Phase | Wall | Share | Notes |
|---|---|---|---|
| prefetch, check wiring, node image, network, state check | 0.6 s | 1% | prefetch 0.1 s: with the lock every artifact and image is a cache hit; emulator image derivation 0.1 s (inputs cached) |
| registry proxy | 0.4 / 0.6 s | 1% | node configuration, the proxy's config, its image, start |
| kind create | 31.2 / 32.0 s | 51-53% | 29.0-31.2 s per cluster; one cluster alone takes 27.5-28.2 s |
| wait ready | 0.4 / 1.3 s | 1% | Kind's own `--wait` already waited for the node |
| registry, registry canary | 1.5 / 1.5 s | 2% | 11 canary pulls per node, in parallel (0.3 s + 1.2 s) |
| coredns | 11.1 / 7.9 s | 13-18% | one Corefile change per cluster (already batched); about 1 s restart, then 6-10 s until the old pods are gone (CoreDNS `lameduck 5s`); 7.5-11.1 s per cluster |
| egress rules, node image blobs, spinnaker accounts | 1.1 / 1.3 s | 2% | 0.5-0.6 s, 0.2-0.3 s, 0.4 s |
| components | 10.9 / 10.3 s | 17-18% | the hub installs only the emulators (4.5 / 3.6 s); each target installs istio 6.2-6.8 s then argo-rollouts 3.5-4.3 s |
| wire | 5.8 / 4.6 s | 8-9% | probe pods 1.7 s, hub_setup 2.4 / 1.2 s (the app's Deployment rollout), egress rules 0.5 s, tokens and Secrets 0.4-0.5 s, verify 0.2 s |

Critical path, roughly: 31-32 s cluster creation, 8-11 s CoreDNS, 10-11 s components, 5-6 s
wiring.

## Single cluster: breakdown (2 runs)

| Phase | Wall (run 1 / run 2) | Share | Notes |
|---|---|---|---|
| prefetch, check wiring, node image, network, state check | 0.6 s | 1% | as above |
| registry proxy | 0.4 s | 1% | |
| kind create | 28.2 / 27.5 s | 50-51% | of which Kind's `--wait` for node Ready: 17.0 s (run 1) |
| wait ready, registry, registry canary | 0.8 / 1.2 s | 2% | |
| coredns | 11.0 / 8.7 s | 16-20% | 1 restart, 4 aliases + 1 rule in one change |
| egress rules, node image blobs, spinnaker accounts | 1.0 s | 2% | |
| components | 10.4 / 10.6 s | 19-20% | **serial in one cluster**: istio 5.3 / 5.9 s, argo-rollouts 2.5 / 2.3 s, emulators 2.6 / 2.5 s |
| wire | 3.9 / 3.9 s | 7% | probe pods 0.9 s, hub_setup 1.5 s, egress rules 0.4 s, tokens and Secrets 0.5 s, verify 0.2 s |

## Legacy single cluster (2 runs)

65.1 s and 68.4 s in total. registry proxy 0.4-0.6 s, kind create 30.4 / 30.6 s, wait ready
6.6 / 6.8 s (Kind 0.17 returns before CoreDNS rolled out), coredns 8.6 / 12.2 s, components
12.5 / 12.6 s (istio 5.1 / 5.2 s: no real gateway on arm64; argo-rollouts 2.9 / 2.8 s;
emulators 4.6 s), wire 4.5 / 4.1 s (hub_setup 2.1 / 1.6 s, probe pods 1.0 / 1.1 s).

Legacy three clusters (2 runs, 81.2 s and 81.1 s in total): kind create 33.3 / 34.4 s, wait
ready 5.8 / 12.7 s, coredns 21.1 / 15.1 s (11.5-21.1 s per cluster), components 11.5 / 11.1 s
(hub emulators 4.2 / 3.7 s; targets istio 5.4-8.7 s, argo-rollouts 2.0-4.4 s), wire 5.5 / 4.0 s.
The legacy profile's waits for node and CoreDNS vary most between runs.

## Why the long waits are long (verified in the clusters)

* **Argo Rollouts readiness.** The pinned `install.yaml` (1.8.3 and 1.4.1) gives the controller
  `readinessProbe: {initialDelaySeconds: 10, periodSeconds: 5}`, so `rollout status` cannot
  return before 10 s, and 15 s if the first probe misses. This happens twice per target on
  `up`: at install and again after `target_setup` changes the notification ConfigMap (which
  restarts the controller). Pod timeline seen: started 01:55:24, Ready 01:55:38.
* **Istio gateway readiness.** The injected readiness probe of the gateway pod has
  `periodSeconds: 15` (`/healthz/ready` on 15021, from istiod's injection template). If the
  first probe runs before Envoy has its config the pod becomes Ready 15 s later: this is the
  bimodal 0.5 s / 15 s `istio wait ready`. Seen: created 01:54:50, Ready 01:55:05.
* **CoreDNS.** The Corefile has `health { lameduck 5s }`; old pods answer for 5 s after the
  restart, which is why Mockyard waits for them to be deleted (docs/poc-findings/multicluster.md).
  The 8-11 s per change is that, plus the rollout.
* **`kind delete`.** Kind's node containers have `StopTimeout 10` and stop signal
  `SIGRTMIN+3`; systemd in the node does not finish within 10 s, so every delete waits the full
  timeout: `kind delete cluster` 10.5 s, `podman rm -f -t 0` of the same kind of node 0.2 s
  plus `podman volume rm` of its `/var` volume 0.2 s (measured on scratch clusters).
* **Tag resolution.** `RegistryClient.pull` resolves a tag at the registry on every call when
  online, and an `up` asks for some images more than once (the prefetch, the derived images'
  bases, the registry proxy's image); within one `up` each is resolved once. With a lock
  (digests) or offline, it reads the cache: the no-op `up` with the lock takes 3.2-4.6 s.

## The registry proxy's share of `up`

Measured 2026-11-14 on `examples/reference/mockyard-single.yaml`: `registry proxy` (write the
node configuration and the proxy's config, check its image, start the container and wait for
its start record) 0.42 s, `registry canary` (11 canary pulls per node, in parallel) 0.13 s (1.2 s
with three clusters), `up` in total 53.9-56.3 s (images in the host cache; see "Totals"); the
first `up` on a machine also loads the Python base image into the runtime (a few seconds,
once). Images are pulled when the first pod that needs them starts, inside each component's
own wait: in the proxy's PoC the five images of this topology took 3.2 s pulled one after
another and 1.6 s in parallel, about 0.4-1.0 s per image, bounded by containerd's unpack rather
than the proxy (docs/poc-findings/registry-proxy.md). A pull through the proxy of an
undeclared image fails in under 0.1 s; the pod reaches `ErrImagePull` about 0.9 s after
`kubectl apply`. The local-image loop (tiny app on Alpine):
`podman build` plus `mockyard reload` to Ready 2.1 s, of which `reload` 1.1-1.2 s; `podman
build` plus `kubectl rollout restart` with `imagePullPolicy: Always` 2.0 s (both profiles,
`tests/live/test_live_local_image.py`).

## What runs in parallel today, and what is serial

Parallel across clusters (one thread per cluster): `kind create`, the readiness wait, CoreDNS
changes, egress rules, the node image's layer-blob prune, component installation (each cluster
runs its own components **in order**; their pods pull images as they start), probe pods,
service-account tokens, target aliases, target_setup, verification, `kind delete`.

Serial: prefetch (files and images one at a time), the node image, the phases themselves (no
phase starts before the previous one finished in every cluster: the hub, done with its
components after 3.6-4.5 s, waits about 6-7 s for the targets), and inside a cluster: Istio then
Argo Rollouts then the emulators then Jenkins; everything in `wire` except the per-cluster steps
above (kubeconfig Secrets, Spinnaker accounts, hub_setup, expose run one after another).

## The test loops

On a kept single-cluster environment (`--mockyard-backend cluster --mockyard-no-up`, 3 runs of
a module with the reference first release and an empty second test):

| | Cluster backend (attach) | Local backend (no cluster) |
|---|---|---|
| pytest process, start to finish (2 tests) | 18.6-20.9 s | 2.5-2.7 s (worked example + 1 empty test) |
| pytest start (`pytest_configure`) to the first test body | 3.2-3.3 s | 0.6-0.7 s |
| session setup | 0.8-0.9 s: status 0.4-0.6 s, port-forwards 0.1 s each, control healthy 0.1 s | 0.5-0.6 s: `mockyard serve all` start 0.4-0.5 s |
| `yard.reset()` | 2.30-2.68 s (mean 2.41 s): **app quiet period 2.0 s**, control 0.28 s at baseline and 0.62-0.67 s after a release (Spinnaker deletes what it applied), app resets 0.005 s | 0.10-0.12 s (control 0.11 s: two 50 ms quiesce windows) |
| first release, merge -> `rolled_out` | 9.1-11.2 s (pipeline 5.2 s at timing scale 0.2; the helper polls every second) | n/a |
| time inside `wait_*` helpers | 9.1-11.1 s of 12.4-14.5 s of test bodies | 0.1 s of 1.0 s |
| fixture overhead per test (setup + teardown) | 2.3 s | 0.12 s |

So an emulator-only test iterates in about 2.5 s on the local backend against about 4 s of
fixed cost plus the scenario itself on a kept cluster; most of the cluster's fixed cost is the
reset's quiet period. Bringing the cluster up inside the session (`up` instead of attach) adds
the `up` above (nested under `session start` in `yard.timings`).

## Smaller emulator image (done)

The emulator image moved from `python:3.12-bookworm` to `python:3.12-slim-bookworm` plus the
server-side part of Debian's `git` and a few debugging tools, all from pinned `.deb` files
(docs/fetch.md). Sizes measured 2026-11-13 with the previous recipe built in the same session
as "old"; the VM disk row for the new image was measured 2026-11-14 (df delta after `up`, warm
cache, lock file present, same method as in "Method").

| | old (bookworm) | new (slim + debs) |
|---|---|---|
| compressed, linux/arm64 / linux/amd64 | 377.3 / 388.7 MiB | 70.9 / 73.4 MiB |
| unpacked (`podman image inspect`), arm64 / amd64 | 1125 / 1125 MB | 249 / 226 MB |
| build from an empty cache (downloads included), arm64 | 22.3 s | 11.0 s (amd64 9.9 s) |
| build, warm (inputs and layers cached) | 0.08-0.09 s | 0.09-0.10 s |
| VM disk used by the environment (df delta after `up`), single / three | not measured | 1829-1830 MiB / 3773-3779 MiB |
| offline bundle, single-cluster reference (arm64) | 75 blobs, 962 MiB | 86 blobs, 660 MiB |

* The debugging-tools layer (curl, less, procps) adds 1.7 MiB compressed / 5 MB unpacked.

## Speed-ups 1-4 (done)

Options 1, 2, 3 and 6 of the ranked list below were implemented: the Rollouts notification
setup is applied before the controller first starts (no restart on `up`; a later `wire` that
changes its data still restarts it), the Rollouts controller's readiness probe is asked after
1 s and every second (in memory) and istiod sets `global.proxy.readinessPeriodSeconds=1` for the
gateway (both part of the Istio harness tuning, docs/topology.md), each image reference is
resolved at most once per `up`, the reference examples have lock files, and `down` removes the
node containers and their volumes directly. The current times are in "Totals" and the phase
tables above.

Checked live (2026-11-13): the gateway pod's probe is `periodSeconds: 1`; the Rollouts
Deployment is at generation 1 with one ReplicaSet and no `restartedAt` after `up` (modern and
legacy); a `wire` with unchanged data restarts nothing, a `wire` after the live ConfigMap's data
was changed restarts it (modern 5.4 s, legacy 12.6 s); after `down` no node container and no
`<node>=true` volume is left; notifications still reach the stand-in (the reference modules
assert it). With `istio: {harness_tuning: false}` istiod requested 500m/2Gi, the gateway Service
was a `LoadBalancer`, both HPAs existed, `status` was healthy and its egress check reported
`metadata.google.internal:53/udp from istio-ingress/istio-ingress-...`.

**Lock files.** `examples/reference/*.lock.yaml` (arm64 and amd64, Kind for four host
platforms) were generated with `mockyard lock update -f <topology> --platform
linux/arm64,linux/amd64 --host-platform darwin-arm64,darwin-amd64,linux-amd64,linux-arm64`;
`up` reads them by default (`<topology>.lock.yaml`). `tests/cluster/test_reference_locks.py`
fails when a topology or profile needs an image, chart or binary its lock does not pin (and
names it), so a profile bump cannot leave a stale lock behind. Derived images (the emulator
image) are recorded but not part of the guard: their names change with Mockyard's own source
and `up` rebuilds them from the locked inputs. None of the reference topologies enables
Jenkins; a Jenkins-enabled example's lock would need regenerating after the Jenkins pins change.

## Speed-up options, ranked

Savings are on the measured critical path (wall time), per `up` unless stated; "3c" = three
clusters, "1c" = single cluster. Options marked done are implemented; the figures in the "time it targets" column of those are the ones that motivated them.

| # | Option | Measured time it targets | Estimated saving | Risk | Effort |
|---|---|---|---|---|---|
| 1 | **No Rollouts restart on `up`**: apply the `target_setup` objects that are the Rollouts notification ConfigMap/Secret right after the Rollouts manifests and before the controller's first start (keep the restart for later `wire`s that change them) (**done**, see "Speed-ups 1-4" above) | target_setup restart 10.4-10.6 s (modern), 11.6-27.4 s (legacy) | 10 s (3c, 1c); 12-27 s legacy | low: same objects, earlier; needs the rendered setup available at component time (it is, `check_wiring` renders it first) | small  |
| 2 | **Shorter readiness gates**: in-memory rewrite of the Rollouts Deployment's readinessProbe (`initialDelaySeconds` 10 -> 1, period 5 -> 1) and an explicit `readinessProbe` (period 1-2 s) through the gateway chart's `readinessProbe` value (**done**, see "Speed-ups 1-4" above) | argo wait 10.0-16.6 s; gateway wait 0.5 or 15 s | 8-14 s 1c (both waits are serial there), 9 s 3c (argo; plus the 15 s gateway outliers) | low: probes only decide when the pod is Ready; the pinned files stay verified | small  |
| 3 | **Tag resolution once, or not at all**: memoize resolved tags per run (later steps re-resolved what prefetch just resolved), resolve the remaining ones in parallel, and recommend/auto-create a lock (`mockyard lock update`) so `up` reads digests from the cache (**done**, see "Speed-ups 1-4" above) | prefetch 5.6-6.0 s + a second resolution 2.9-3.1 s; no-op `up` 12.3 s | 3 s (memo) to 8.5 s (lock) per `up`; no-op `up` 12.3 -> 3.7 s | low (memo, lock); a time-based tag cache would change "always the newest tag" semantics | small  |
| 4 | **Parallel components within a cluster**: Argo Rollouts needs only Istio's CRDs (`istio-base`, done 0.6-1.0 s into Istio), not a Ready gateway; the hub's emulators need neither | 1c components 10.4-10.6 s (istio 5.3-5.9 + argo-rollouts 2.3-2.5 + emulators 2.5-2.6); 3c targets 9.7-10.9 s (istio 6.2-6.8 + argo-rollouts 3.5-4.3) | at most the argo-rollouts time that overlaps Istio's waits: 2.3-2.5 s (1c), 3.5-4.3 s (3c) | medium: `after` becomes "after CRDs of"; the controller must still see VirtualService support at start | medium |
| 5 | **Patch CoreDNS before it ever starts and skip Kind's `--wait`**: CoreDNS pods should stay Pending until the node is Ready (not-ready taint), so a Corefile written right after kubeadm finishes would be the one they start with: no restart, no lameduck. An expectation, not verified here: a PoC first | coredns 8.8-11.3 s | 10 s (no restart) | medium: must detect "CoreDNS already started" and fall back to the current restart; egress collection before the restart is moot then | medium |
| 6 | **Faster `down`**: `podman rm -f -t 0` the node containers and `podman volume rm` their `/var` volume (label `<node>=true`) instead of `kind delete` (**done**, see "Speed-ups 1-4" above) | `down` 11.4-11.8 s (1c and 3c) | about 10.5 s (down to about 1 s) | low: the environment is being deleted; still remove kubeconfigs and the network as now | small  |
| 7 | **Adaptive reset quiet period**: skip or shorten `app.reset_quiet` when nothing of the old epoch can still arrive (no Rollout was deleted, no notification in flight), or wait for "no inbound call for N ms" instead of a fixed 2 s | 2.0 s of the 2.3-2.7 s reset | up to 2 s per test (85% of the reset) | medium: the quiet period exists for late Rollouts notifications; needs an observable "in flight" signal | small-medium |
| 8 | **Smaller emulator image**: done, see "Smaller emulator image" above | 396 MB archive, 1125 MB unpacked | 74 MB archive, 249 MB unpacked | | done |
| 9 | **Start the application under test while the targets install** (hub_setup right after the emulators) and overlap the rest of `wire` | hub idle about 6-7 s (3c: its components take 3.6-4.5 s, the targets' 9.7-10.9 s); hub_setup 1.1-2.4 s, probe pods 1.3-1.8 s | 1-3 s (3c), none 1c | low-medium: hub_setup must not depend on target state | medium |
| 10 | **Reuse instead of recreate**: keep environments between runs (`--mockyard-keep`, `--mockyard-no-up`, attach) and make the no-op `up` cheap (#3; skip re-applying unchanged emulators/Jenkins, skip the probe pods' re-apply when present) | full `up` 54-63 s vs no-op 3.2-4.6 s (with the lock) | 50-60 s per test session that can attach | none for tests that reset properly; topology changes still need recreation | small (docs, defaults) |
| 11 | **Snapshot/restore of a provisioned cluster** (etcd, certs, CRDs, components) | kind create + coredns + components: 47-56 s (single and three clusters, modern) | in theory most of it | very high: kubeadm certificates and the kubelet are bound to the node name and IP; Kind names include the environment; the node IP changes with every container (docs/poc-findings/multicluster.md); not feasible with Kind + Podman here without re-running kubeadm | very large |
| 12 | **Helm `--wait` strategies** | helm upgrade calls 0.2-1.0 s each, istiod rollout 2.0 s | none: Mockyard already installs without `--wait` and waits only for what it needs; `--wait` would add time | | |
| 13 | **Fewer probes / shorter poll intervals** | verify 0.2-0.3 s (one attempt passes; 40 lookups per name), emulators healthy 0.0 s (first poll), Gateway acceptance 0.3-0.4 s | under 0.5 s | | |

The largest items left are `kind create` (27-34 s, not compressible with Kind) and CoreDNS
(8-21 s on the modern and legacy reference topologies).

## Surprises in the data

* `kind create` barely slows down when three clusters are created at once (28 s alone, 29-33 s
  each for three).
* The CoreDNS change costs 8-11 s on the modern profile because of the 5 s `lameduck` and the
  rollout, which is as much as all of the components together on one cluster.
* A code change in `mockyard` gives a new emulator image tag (the source is an input), but
  deriving it from cached inputs takes only 0.5 s (3.6 s from a cold cache).
