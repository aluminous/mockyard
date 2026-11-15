# The legacy lane: Kubernetes 1.21, Argo Rollouts 1.4.1, Istio 1.10.6

The `legacy` profile reproduces the old production platform: **Kind 0.17.0 with Kubernetes
1.21.14, Argo Rollouts 1.4.1 and Istio 1.10.6**. Any cluster of a topology can use it
(`profile: legacy`), alone or next to `modern` clusters (Kubernetes 1.31.14, Rollouts 1.8.3,
Istio 1.25.5). Topologies ready to run:

| File | Clusters |
|---|---|
| `examples/reference/mockyard-legacy.yaml` | the reference scenario, hub + 2 targets, all legacy |
| `examples/reference/mockyard-legacy-single.yaml` | the reference scenario, one legacy cluster |
| `examples/reference/mockyard-mixed.yaml` | modern hub, modern `target-a`, legacy `target-b` |
| `examples/reference/mockyard-mixed-legacy-hub.yaml` | legacy hub, two modern targets |
| `examples/topologies/legacy-three-cluster.yaml` | the M1 smoke: legacy, Rollouts only |

```bash
uv run mockyard up -f examples/reference/mockyard-legacy.yaml --workspace .
uv run mockyard status -f examples/reference/mockyard-legacy.yaml --workspace .
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_legacy_istio.py        # Istio canary
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_legacy_reference.py    # reference, 3 clusters
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_legacy_reference_single.py
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_mixed.py
MOCKYARD_LIVE=1 uv run pytest tests/live/test_live_legacy_offline.py      # from a bundle
```

Requirements on top of the modern ones: **rootful Podman or Docker** (Kind 0.17 refuses
Kubernetes 1.21 on rootless Podman). On arm64 machines istiod runs a published arm64 pilot
image, pulled and cached like every other pinned image (see "The arm64 pilot image").

## Pulling through the registry proxy (containerd 1.6.9)

Legacy nodes pull through the environment's registry proxy like modern ones
(docs/topology.md, "Images and the registry proxy"), but their containerd (1.6.9) needs more:

* **No `_default`.** containerd 1.6 ignores `certs.d/_default/hosts.toml`, so the nodes get one
  directory per registry host: every host of the inventory's images, of the declared local
  images, and `docker.io`, `quay.io`, `ghcr.io`, `gcr.io`, `registry.k8s.io`, `k8s.gcr.io`,
  `public.ecr.aws`, `mcr.microsoft.com`, `registry.gitlab.com`, `nvcr.io` and `localhost`.
* **`config_path` patched in at create time.** Kind 0.17's node config has `config_path = ""`
  and a `registry.mirrors` block (`k8s.gcr.io` -> `registry.k8s.io`), and 1.6 refuses both
  together. The generated Kind config therefore carries a merge patch
  (`[plugins."io.containerd.grpc.v1.cri".registry] config_path = "/etc/containerd/certs.d"`)
  and an RFC 6902 patch removing `/plugins/io.containerd.grpc.v1.cri/registry/mirrors`.
  Nothing needs that mirror: the node's own images are baked in. No containerd restart is
  needed, and directories added later are used by the next pull.
* **The `[host]` table is required.** A `hosts.toml` with only `server = ...` is rejected by
  1.6 with only a journal line, after which it pulls from the real registry; Mockyard's
  files always carry both.
* **What remains possible.** A reference to a registry host with no directory still goes to
  the real registry. The canary at every `up` proves the configured hosts; anything else is an
  egress attempt from the node (reported, or reset with `egress: {mode: block}`).

## What is real and what is substituted

| Part | amd64 nodes (CI) | arm64 nodes (Apple Silicon, this repo's dev machine) |
|---|---|---|
| Kubernetes 1.21.14 (Kind 0.17.0 node image, pinned digest) | real | real (native arm64 node image) |
| Argo Rollouts 1.4.1 controller and CRDs | real | real (multi-arch image) |
| Istio CRDs (`base` chart) | real | real |
| istiod: validation webhook, sidecar injector config, xDS, CA | official `docker.io/istio/pilot:1.10.6` | **`pilot-discovery` 1.10.6 built for arm64 from the release source** (same version, revision and Go 1.16.9 as upstream's binary), the image `ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6` pinned by digest (see "The arm64 pilot image") |
| Ingress gateway (`istio-ingress/istio-ingressgateway`) | official `docker.io/istio/proxyv2:1.10.6` from the 1.10 gateway chart | **placeholder**: a pod with the chart's names and labels answering 503 on 8080 |
| Gateway `istio-ingress/mockyard-gateway`, VirtualServices, Argo's weight reconciliation | real | real |
| Ingress traffic through Envoy | real | **not proxied** |
| CoreDNS rewrites (CoreDNS 1.8 regex syntax) | real | real |

Why: Istio 1.10's images are linux/amd64 only, and their Go 1.16 runtime crashes under x86
emulation on arm64 (`lfstack.push invalid packing`, the old harness's finding). The proxy
image carries an amd64 Envoy and an amd64 `pilot-agent`, so there is no native 1.10 gateway
to run. On arm64 the gateway is therefore a placeholder: the `Gateway` selector matches a
running pod, istiod validates Gateways and VirtualServices for real, Argo Rollouts reconciles
VirtualService weights for real; only requests to the ingress are not proxied (they get
`503 mockyard: Istio 1.10.6 ingress gateway placeholder (arm64)`). `mockyard status` says so
on every such cluster, as a warning:

```
warn istio: Istio 1.10.6 on linux/arm64: published pilot image
     ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6@sha256:41a1a7be...; placeholder
     ingress gateway: ingress gateway is a selector-compatible placeholder: ... ingress
     traffic is NOT proxied in this lane ...
```

**The amd64 path is implemented and unit-tested but was not run** (the development machine is
arm64; emulating the official images is exactly what crashes). On amd64 Mockyard installs the
official images unchanged and the real 1.10 gateway chart. Treat amd64 CI as the authority
for ingress behaviour on 1.10 and run `tests/live/test_live_legacy_istio.py` there once.

No harness workload joins the mesh and no namespace is labelled for injection, on either lane,
as on modern.

## Istio 1.10 differences Mockyard handles (and a test author must know)

The install is chosen per **version family** (`mockyard.cluster.components.istio.family_for`:
1.10, or 1.22 and later; anything else is refused), never by string checks:

| | Istio 1.10.6 | Istio 1.25.5 |
|---|---|---|
| Charts | no Helm repository carries 1.10; the release archive `istio-1.10.6-linux-amd64.tar.gz` (pinned URL + sha256) has `manifests/charts/{base, istio-control/istio-discovery, gateways/istio-ingress}` | `base`, `istiod`, `gateway` .tgz from `istio-release.storage.googleapis.com/charts` |
| Pilot image value | `pilot.image` (a full reference when it contains `/`); global hub/tag left alone so the injection template keeps the official proxy | `pilot.image` |
| Gateway chart values | `gateways.istio-ingressgateway.*`; `global.hub=docker.io/istio`, `global.tag=1.10.6` must be set (the chart defaults to `gcr.io/istio-testing:latest`) | top-level `service.type`, `resources`, `imagePullPolicy` |
| Gateway labels / Deployment | `istio: ingressgateway`, `istio-ingressgateway` | `istio: ingress`, `istio-ingress` |
| `networking.istio.io` versions served | `v1alpha3`, `v1beta1` (**no `v1`**) | `v1`, `v1beta1`, `v1alpha3` |
| Cloud-metadata lookup | istiod: none (only `pilot-agent` probes GCP/AWS/Azure; 1.10 has no `CLOUD_PLATFORM` switch) | `CLOUD_PLATFORM=none` on istiod and the gateway |
| VirtualService validation | weights of a route must add up to 100 (rejected by `validation.istio.io`) | relaxed |

**Write VirtualServices (and Gateways, DestinationRules) as `networking.istio.io/v1beta1`**:
both versions serve it. The reference manifest does (`examples/reference/config/ghes/repos/
acme/release-app/manifests/rollout.yaml`). Read them by resource name
(`virtualservices.networking.istio.io`), as `RolloutProbe` does, and the API server picks a
served version.

**Egress on 1.10:** on arm64 the egress report of every legacy cluster is empty (no
pilot-agent runs). On amd64 the real gateway's `pilot-agent` runs the 1.10 platform
discovery, which looks up `metadata.google.internal` and tries `169.254.169.254`; 1.10 has no
switch to turn that off short of making the agent believe it is on GCP (`GCE_METADATA_HOST`),
which Mockyard does not do (pristine Istio). Expect those attempts in the egress report on
amd64 (unverified here), and put `metadata.google.internal` in `egress.allow` if they bother
you; `egress: {mode: block}` makes them fail at once.

## Argo Rollouts 1.4.1 vs 1.8.3

What the tests and the stand-in rely on behaves the same: canary steps, `setWeight` and
`pause` (timed and indefinite), Istio traffic routing (`virtualService` + `routes`), the
status fields `stableRS`, `currentPodHash`, `pauseConditions`, `phase`, and promotion by
clearing `status.pauseConditions` (`RolloutProbe.promote`). Differences:

* the scale-down deadline annotation is `argo-rollouts.argoproj.io/scale-down-deadline` on
  1.4.1 and `scale-down-deadline` on 1.8 (the probe accepts both);
* the notification ConfigMap (`setup/rollouts-notifications.yaml`, the owner's) works unchanged
  on 1.4.1: default `subscriptions`, the `webhook` service and the `on-rollout-step-completed`,
  `on-rollout-completed`, `on-rollout-aborted` triggers; the stand-in receives the same
  `step-completed` / `completed` events from both versions (the reference tests assert it);
* Rollouts 1.4.1 patches VirtualServices through `networking.istio.io/v1alpha3` (its
  default), which both Istio versions serve.

## The arm64 pilot image

Upstream publishes no arm64 `pilot-discovery` for 1.10. On arm64 nodes istiod runs an image
of `pilot-discovery` 1.10.6 built for linux/arm64 from the exact release source (upstream
revision `fd053c6165d21105d66dac6e3d0649db2dde5b86`, Go 1.16.9 and the release's own build
flags, as upstream's amd64 binary). The packaged `legacy` profile pins it by index digest,
plus the arm64 manifest digest every fetch checks:

```yaml
istio:
  native_pilot:
    image:
      ref: ghcr.io/aluminous/cloud-backports/istio-pilot:1.10.6@sha256:41a1a7befe22b6ddd37816956cc83ceef66c5ac6810187e323fbdf5df175f124
      platforms: {linux/arm64: "sha256:3fc88512c233dc08937c93e6fd4119cfc13f801900fa04ea47fa76761e78d4a0"}
```

`native_pilot.image` is required whenever `native_pilot` is set; a profile without
`native_pilot` runs Istio 1.10 on amd64 nodes only (on arm64 `up` refuses it before creating
anything).

The image is public (anonymous pulls from ghcr.io). It is handled like every other pinned
image: the inventory lists it for arm64 nodes only (`only_platforms: [linux/arm64]`), the lock
and bundles carry it by digest, `up` fetches it into the cache, the registry proxy serves it to
the nodes that run that Istio, and the chart gets `pilot.image=<the tag>`. `up`
logs `istio: clusters ... run the published Istio pilot image ... (pinned in the profile;
their ingress gateway is a placeholder ...)`, and `status` names the image in each cluster's
`istio` warning. The linux/amd64 entry of the same index is upstream's
`docker.io/istio/pilot:1.10.6` unchanged; amd64 nodes run `docker.io/istio/pilot:1.10.6`
itself, as before.

**Where it comes from.** The image is built and published by
[cloud-backports](https://github.com/aluminous/cloud-backports) (release `istio-pilot-1.10.6`;
its `published.yaml` asset lists the digests above). Its `BUILDING.md` builds the same image
from source with every input pinned (source archive, Go toolchain image, module set) and
checks the result against the pinned binary sha256
`b851b0b5af62ea9b57f2ef51b5c7ee31e624d6e4c1f06a3892c5acb778973c44`; its `verify-image.sh`
compares a published image's binary with that pin. The index and the arm64 image each carry
a GitHub build-provenance attestation (the amd64 entry is upstream's image and has none):

```
gh attestation verify oci://ghcr.io/aluminous/cloud-backports/istio-pilot@sha256:<digest> --owner aluminous
```

**A mirror or a self-built image.** Two existing settings cover it:

* A registry mirror for ghcr.io (`MOCKYARD_REGISTRY_MIRRORS="ghcr.io=mirror.corp/ghcr-remote"`,
  docs/fetch.md) changes where the fetcher downloads from; the image name and digests stay
  the published ones, so the profile, the lock and the pods are unchanged. Credentials go in
  a docker-style auth file (`MOCKYARD_REGISTRY_AUTH_FILE` or `--auth-file`).
* A different image (a copy pushed under another name, or one built from cloud-backports):
  copy `src/mockyard/profiles/legacy.yaml` to a file next to the topology, change
  `istio.native_pilot.image` (ref with its index digest, and the arm64 manifest digest), and
  point the legacy clusters at it (`profile: ./legacy-mine.yaml`, docs/topology.md), then run
  `mockyard lock update -f <topology>`.

## The Spinnaker emulator's kubectl and Kubernetes 1.21

The emulator image ships kubectl v1.31.14 (the recipe pin); a 1.21 API server is 10 minor
versions away, far outside kubectl's supported skew of one. What the reference scenario uses
was checked against 1.21.14 on every run (`kubectl_skew_probe` in
`tests/live/test_live_legacy_reference.py`, and the whole scenario): client-side
`apply -f - -o json` of Rollout, Service, VirtualService, ConfigMap and Deployment objects,
`get <kind>.<group> <name> -o json --ignore-not-found`, `get` lists, `delete --wait=false`,
`get --raw /readyz`, versioned ConfigMaps with reference rewriting (the `KubectlDeployer`
test).

**Finding: it works, reliably, for everything the scenario uses**, on every run (three-cluster,
single-cluster, mixed; each module run twice): apply, read-back with uids, versioned ConfigMaps,
reset deletes, and the recorded `Error from server (NotFound): error when creating "STDIN":
namespaces "release-app" not found` text, byte for byte. kubectl prints exactly one warning,
and only for `kubectl version` (`version difference between client (1.31) and server (1.21)
exceeds the supported minor version skew of +/-1`); apply/get/delete print none. So no older
kubectl was added to the emulator image.

One difference a test author must know: **unknown fields are rejected on both, with different
text**. A 1.31 server does strict field validation itself (`Error from server (BadRequest):
error when creating "STDIN": ConfigMap in version "v1" cannot be handled as a ConfigMap: strict
decoding error: unknown field "bogus"`); a 1.21 server cannot, so kubectl validates client-side
from the OpenAPI v2 document (`error: error validating "STDIN": error validating data:
ValidationError(ConfigMap): unknown field "bogus" in io.k8s.api.core.v1.ConfigMap; if you
choose to ignore these errors, turn validation off with --validate=false`). The same holds for
Rollout fields (`ValidationError(Rollout.spec): unknown field "bogusField" in
io.argoproj.v1alpha1.Rollout.spec`). Real Clouddriver 1.25.4 (kubectl 1.18) against a 1.21
cluster gives the client-side form, so the legacy lane is the closer one here; do not assert
on that message's exact text across versions.

## Mixed topologies

Profiles are per cluster, so one environment can mix them. Both directions were run
(`tests/live/test_live_mixed.py`):

* **Modern hub, one modern and one legacy target** (`mockyard-mixed.yaml`): works completely.
  Bring-up, wiring in both directions (the emulator's Spinnaker accounts and the stand-in's
  kubeconfig contexts reach a 1.31 and a 1.21 API server; both targets resolve and reach the
  hub's NodePort aliases, the legacy one through the CoreDNS 1.8 regex rewrite), and the whole
  reference scenario releasing to both targets at once: three first releases with resets, the
  second release with a 50/50 canary in Istio 1.25.5 and Istio 1.10.6 simultaneously, the
  webhook-stage failure, the partial failure (the legacy target missing its namespace), no
  undeclared image, no egress. Rollouts 1.8.3 and 1.4.1 notifications arrive at the stand-in the same way.
* **Legacy hub, two modern targets** (`mockyard-mixed-legacy-hub.yaml`): works: bring-up,
  wiring, a first release and a canary release in both targets. The emulator Pod and the
  stand-in run unchanged on Kubernetes 1.21.

What Mockyard had to handle for mixing (fixed in M10): two Kind CLIs (0.31 and 0.17) and two
sets of Rollouts manifests in one lock (their version is part of the lock entry's key), and
images needed on some node platforms only. `down` deletes all clusters with the hub's
Kind CLI; that works across 0.17 and 0.31.

## Measured (arm64, Podman machine with 10 GiB, 5 CPUs)

Fresh runs of each module (2026-11-13), from `.mockyard/m8-numbers/<env>.json` and the test
output; the bring-up, `down` and disk rows are from `up` and `down` runs of the topologies on
2026-11-14 (two runs each, packaged lock files except for the Istio canary topology, with every
image in the host cache; conditions in docs/performance.md, "Method"). VM disk is "free before
minus minimum free" in the Podman VM from `up` to healthy.

| | Legacy Istio canary (`m10-istio`, 3 clusters, no emulators) | Legacy reference, 3 clusters (`m10-ref`) | Legacy reference, single (`m10-solo`) | Mixed (`m10-mixed`) / legacy hub (`m10-mixed-lh`) |
|---|---|---|---|---|
| Bring-up (`up`, images in the host cache) | 78.5 s, 68.0 s | 81.2 s, 81.1 s | 65.1 s, 68.4 s | 65.2 s, 66.1 s / 70.1 s, 78.4 s |
| First release: merge -> `rolled_out` | | 8.1 s | 10.2 s | 8.1-9.1 s / 18 s (first of a session) |
| Second release with the 15 s canary | 8 s (manual promotion) | 22 s | 21 s | 21.5 s / 21.6 s |
| `yard.reset()` | | 2.3-2.9 s | 2.3-2.8 s | 2.3-2.8 s |
| `down` (`--purge`) | 1.5-1.6 s | 1.5 s | 1.3 s | 1.7 s / 1.5-1.7 s |
| VM memory used, idle -> peak | 1.0 -> 3.5 GB | 1.0 -> 4.0-4.1 GB | 0.9 -> 2.5 GB | 1.0 -> 4.2 GB |
| VM disk used by the environment | 3918, 3966 MiB | 3892, 4048 MiB | 1603, 1613 MiB | 3580, 3680 MiB / 3903, 4029 MiB |

These runs used another packaging of the same arm64 `pilot-discovery` binary (one 39 MB layer
on a distroless base, as the published image), not the published image itself; they are not
re-measured with it yet. The pilot image reaches the nodes like the official images, pulled
through the registry proxy.

Offline (single-cluster legacy; same caveat; the steps of `tests/live/test_live_legacy_offline.py`
through the CLI on 2026-11-14, two runs): `bundle export` 0.6 s, import into an empty cache
0.6 s, offline bring-up 73.3 s and 71.6 s in a fresh workspace (78 blobs, 632 MiB; the VM disk
used 1596-1605 MiB). The first release (10.1 s, measured 2026-11-13) was not repeated; that
test asserts zero requests and no egress.

## Known limits

* amd64: implemented and unit-tested, not run on the development machine (see above).
* A registry host the legacy nodes have no `hosts.toml` directory for bypasses the registry
  proxy (containerd 1.6 has no catch-all); the egress rules report or block it.
* arm64: ingress traffic is not proxied on legacy clusters; nothing checks Envoy behaviour of
  1.10. A hybrid gateway (native `pilot-agent` + the official amd64 Envoy) is not attempted.
* arm64: istiod runs a pilot image that is not an official Istio image (built from the
  release source by cloud-backports, see "The arm64 pilot image").
