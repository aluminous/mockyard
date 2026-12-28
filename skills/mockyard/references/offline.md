# Offline operation and hermetic egress

Mockyard can bring an environment up with **no network access at all** once its inputs are
in a bundle, and it **shows (or stops) anything inside a cluster that tries to reach the
outside**. Both work behind a TLS-intercepting middlebox and in airgapped CI.

- Fetcher, cache, lock and bundle format: [fetch.md](fetch.md).
- How egress is observed and blocked, and what was measured: poc-findings/egress.md (Mockyard repository: `docs/poc-findings/egress.md`).

## What `up` needs from outside: the inventory

One function, `mockyard.cluster.inventory.build_inventory`, lists every outside artifact
`mockyard up` needs for a topology. `up`, `lock update -f`, `bundle export -f`, `bundle
verify -f` and `doctor` all use it, so they cannot drift apart:

| Artifact | From | Lock entry |
|---|---|---|
| Kind CLI of each profile, per host platform (`darwin-arm64`, `linux-amd64`, ...) | profile `kind.sha256` | file, purpose `kind-binary`, `host_platform` |
| Node image of each profile | profile `node_image` (pinned by digest) | image |
| Images the clusters run: the probe pod's, each component's (Argo Rollouts, Istio pilot and proxy), the topology's pinned `images:` | profile + topology | image |
| The registry proxy's image: `python:3.12-slim-bookworm` (pinned; the emulator image's base) | Mockyard | image |
| Component manifests and Helm charts (Rollouts `install.yaml`/`notifications-install.yaml`, Istio `base`/`istiod`/`gateway`, or for Istio 1.10 the release archive holding the charts) | profile `artifacts` (the same mapping the component installs from) | file, `manifest` / `helm-chart` |
| Emulator image inputs (with `emulators:`): `python:3.12-slim-bookworm`, Debian's `git` `.deb` (from snapshot.debian.org), kubectl, kustomize, every wheel `uv.lock` selects for the node platform | recipe `emulators` | image + files `os-package`, `tool`, `python-wheel` |
| Jenkins image inputs (with `jenkins:`): the LTS base image and the plugin closure | recipe `jenkins` | image + files `jenkins-plugin` |
| The arm64 Istio 1.10 pilot image (legacy clusters on arm64 nodes) | profile `istio.native_pilot.image` (index digest + arm64 manifest digest) | image with `only_platforms: [linux/arm64]` |
| The derived images' digests (emulators, Jenkins) | built by `lock update` | `derived:` (recipe, name, platform, manifest digest) |
| GHES `source:` repositories (with `emulators.config`): the locked branches and tags of each, as a git bundle | `ghes.yaml` `source:` + `refs:`, resolved by `lock update` | `git:` (repository, source, patterns, refs with object ids; docs/fetch.md "Git sources") |

**Not in the inventory: local images** (`images:` entries with `local:`). They are whatever
the host runtime's image store holds, served to the nodes by the registry proxy
(docs/topology.md, "Images and the registry proxy"): never locked, fetched or bundled.
`up --offline` logs `offline: local images are not part of the cache or of bundles; they are
served from the podman image store: <names>` and works as long as the store has them;
`bundle export -f` ends with `note: local images are not in the bundle (they come from the
podman image store where `up` runs): <names>`.

**Not in the inventory, host prerequisites:** `kubectl`, `helm`, `git`, `curl`, `uv` and the
container runtime. Install them before going offline; `mockyard doctor` checks that `kubectl`
(>= 1.26 recommended) and `helm` (>= 3.8; Helm 4 works) are present and prints their versions.

For the single-cluster reference topology on `linux/arm64`: 6 images, 43 files (4 Kind
binaries, 2 manifests, 3 charts, 14 Debian packages, 2 tools, 18 wheels: `cryptography`,
`cffi` and `pycparser` came with HTTPS) and 1 derived image;
the bundle for one host platform is 89 blobs, 665 MiB (962 MiB before the emulator image moved to
the slim base).

`up` **prefetches** the inventory into the cache before it creates anything (every image,
except that `images.source: runtime` leaves the Kind node image to the runtime). Offline it only
checks the cache. The later steps (Kind, node image, the registry proxy's image, the proxy
serving pinned and derived images to the nodes, components, recipe builds) then find every byte
there. Every download in `up` goes through the fetch package's `Fetcher`: the cache is
the single store and offline mode is enforced in one place.

## Workflow

```
online$  mockyard lock update -f mockyard.yaml           # writes mockyard.lock.yaml
online$  mockyard bundle export -f mockyard.yaml -o env.bundle.tar
         (copy env.bundle.tar and the repository to the airgapped machine)
offline$ mockyard bundle verify env.bundle.tar -f mockyard.yaml   # sufficient? drift?
offline$ mockyard up -f mockyard.yaml --bundle env.bundle.tar     # import, verify, run offline
```

- **`lock update -f <topology>`** writes `<topology>.lock.yaml` next to the topology file (or
  `--lock FILE`). It pins every image tag to its index digest and the platform manifests of
  `--platform` (default: this machine's node platform, `linux/arm64` on Apple silicon), lists
  the Kind CLI for every host platform the profiles pin, keeps digests that are already
  locked (unless `--refresh`), drops entries the topology no longer needs, then builds the
  derived images from the cache and records their digests (`--no-recipes` skips that).
- **`bundle export -f <topology> -o <tar>`** checks that the lock still covers the topology
  (else: run `lock update` again), fetches what the cache lacks, and writes the bundle for
  the node platforms (`--platform`) and host platforms (`--host-platform`, default: this
  machine; add `--host-platform linux-amd64` for a Linux CI runner).
- **`bundle import <tar> [-f <topology>]`** verifies every blob while it extracts and adds it
  to the cache; with `-f` it also writes the bundle's lock as the topology's lock.
- **Git sources** travel like every other artifact: `bundle export -f` fetches each
  `source:` repository's locked state (if the cache lacks it) and puts its git bundle into the
  tar with the state key in the manifest; after `bundle import` (or `up --bundle`), `up
  --offline` seeds the emulator from it without reaching the source. An unpinned branch is
  at the tip it had when the bundle was exported. A git entry whose source or patterns changed
  in `ghes.yaml` since the lock was written is `stale`; one the lock does not have is
  `missing`.
- **`bundle verify <tar> -f <topology>`** says whether the bundle is sufficient for the
  topology **as it is now**, without writing anything. The drift report names each artifact:
  `missing` (needed, not in the bundle: a new image, a platform or host platform the bundle
  was not made for), `stale` (a pin changed since export: another sha256 or URL in a profile,
  another digest), `changed` (a derived image whose inputs changed, for example the source
  tree: it is rebuilt from the cached inputs, but its digest cannot be checked), `extra` (not
  needed any more). Exit code 1 when anything is missing or stale.

Example after changing the Rollouts manifest pin in a copied profile:

```
bundle env.bundle.tar is NOT sufficient for .../mockyard-single.yaml (linux/arm64): 75 blobs, 961.7 MiB verified
  stale    argo-rollouts:install 1.8.3: bundle has sha256 6f4f581dab41..., the topology pins 000000000000...
```

## Offline `up`

`mockyard up --offline` (or `MOCKYARD_OFFLINE=1`, or `--bundle <tar>`, which implies it):

- **No network access by the harness.** The fetcher refuses every cache miss with a message
  naming the artifact, and its curl itself refuses every request (`NoNetworkCurl`), so a code
  path that forgot to check cannot reach the network either.
- **The image source is forced to `curl-oci`**, the cache-backed one (`runtime` would pull).
- **A missing artifact fails before any cluster or network is created**, listing every
  missing artifact and the commands that would fetch it:

  ```
  error: offline: 1 artifact(s) needed by environment 'reference-solo' are not in the cache .../cache:
    - argo-rollouts:install 1.8.3: sha256:6f4f581dab41... not in the cache
  hint: on a machine with network access run `mockyard lock update -f <topology>` and
  `mockyard bundle export -f <topology> -o bundle.tar`, then `mockyard up -f <topology>
  --bundle bundle.tar` here (or `mockyard up` without --offline to download)
  ```

- **Derived images are rebuilt from the cached inputs** (no container build) and checked
  against the digest the lock recorded: same inputs and a different digest is an error
  (another zlib or Python build can do that); changed inputs (a code change) are a warning.
- `mockyard doctor --offline -f <topology>` checks that the cache satisfies the topology
  (git sources included: `git <owner>/<name>: not fetched from <source>`).
- `up --bundle` imports the bundle before it prepares the emulator config, so the GHES
  `source:` bundles come from it.

pytest: `--mockyard-offline` (`MOCKYARD_OFFLINE=1`) and `--mockyard-bundle <tar>`
(`MOCKYARD_BUNDLE`) on the cluster backend.

Measured on the reference machine (`docs/performance.md`), 2026-11-14 (the steps of `tests/live/test_live_offline.py` through
the CLI, which adds about 0.35 s of interpreter start to each command: the single-cluster
reference scenario's topology from a bundle imported into an empty cache, `up --offline` in a
fresh workspace with the proxy variables cleared; two runs, the second without a lock file in
the topology's folder; the images were in the host cache before `bundle export`):

| Step | Time |
|---|---|
| `lock update -f` (warm cache, no lock file yet; includes building the emulator image to record its digest) | 6.0-6.2 s (0.2-0.4 s when the lock exists and only needs the digest) |
| `bundle export -f` (86 blobs, 660 MiB; everything already cached) | 0.5-0.6 s (28 s on 2026-11-13, when 547 MiB had to be downloaded first) |
| `bundle import` into an empty cache (every blob hashed) | 0.6 s |
| `up` offline, single cluster with emulators, Istio and Rollouts (images through the registry proxy from the imported cache) | 61.3 s, 60.1 s |
| `up` offline, single cluster, legacy profile (`mockyard-legacy-single.yaml`; 78 blobs, 632 MiB) | 73.3 s, 71.6 s |
| VM disk used by the offline `up` (free before minus minimum free), modern / legacy | 1789-1814 MiB / 1596-1605 MiB |
| first release, merge to Rollout Healthy in both namespaces (measured 2026-11-13, before the other rows; not repeated) | 18 s |

`tests/live/test_live_offline.py` asserts that zero requests reach the fetcher's curl, that no
undeclared image is requested, that the rebuilt emulator image has exactly the digest the
bundle's lock recorded, and that no egress attempt is reported. The
three-cluster reference topology needs the same blobs (its clusters run the same images).

## `doctor` on a corporate network

`mockyard doctor -f <topology>` adds the fetch checks to the machine checks:

- `curl`: version, TLS backend, where it gets its trust from, proxy variables (masked).
- `tls`: TLS interception on the path to `registry-1.docker.io`, with the issuer.
- `ca-export`: when interception is detected, the corporate CA is written to
  `<workspace>/.tools/corp-ca.pem` (or `--export-ca FILE`) and the path is printed.
- `inventory`: what the topology needs and whether a lock exists.
- `reachability`: every host the artifacts come from, including token realms and the CDN
  hosts blobs redirect to: the allowlist to hand to a network team (for the reference topology:
  `auth.docker.io, blob.istio.io, cdn01.quay.io, dl.k8s.io, files.pythonhosted.org, github.com,
  istio-release.r2.istio.io, production.cloudfront.docker.com, quay.io,
  registry-1.docker.io, release-assets.githubusercontent.com`).
- `--offline`: no probes; `offline-cache` says whether the cache holds every artifact, and
  `hosts` lists the hosts without redirect discovery (known CDN targets added).

## Default image source

**`curl-oci` is now the default when the system curl exists** (`images.source` unset), with
`runtime` as an explicit fallback (`images: {source: runtime, refs: [...]}`) and the
automatic choice when there is no curl. Reasons: it is the only path that works offline, the
only one bundles exercise, the one whose TLS behaviour `doctor` diagnoses behind the
middlebox (the runtime pulls inside the Podman VM, which does not see a CA added to the macOS
keychain), and the node image and every image the nodes pull are digest-checked from one
cache. It has not
been run through the corporate middlebox yet (`pocs/fetch/run.sh` is the re-run for that).

## Egress: report and block

```yaml
egress:
  mode: report          # report (default) | block | off
  allow: [pypi.org, 203.0.113.0/24]   # hostnames (with subdomains) or CIDRs
  fail_tests: false     # true: `yard` fails a passing test that produced egress
```

Two layers in every cluster (details and measurements in
poc-findings/egress.md (Mockyard repository: `docs/poc-findings/egress.md`)); Istio and NetworkPolicy are not involved:

1. **DNS (names, by pod).** CoreDNS logs every query; the report keeps names outside the
   environment (not the cluster domain, the runtime's domain, node names, the in-cluster
   aliases, exposed hostnames or the allowlist). The node's search domains get server blocks
   that answer search-list expansions of the environment's own names locally, so they do not
   leak to the host's resolver. `block`: outside names get NXDOMAIN at once.
2. **Packets (backstop for traffic without DNS).** A `MOCKYARD-EGRESS` chain in each node
   (FORWARD for pods, OUTPUT for the node and hostNetwork pods) records every new flow to a
   destination outside the cluster subnets, the runtime network and the allowlist, per
   source, destination and port. `block`: such flows are rejected (TCP reset), fast, and
   still recorded.

Each attempt has `destination` (name or IP), `kind` (`dns` or `ip`), `port`, `protocol`,
`namespace`/`pod` of the source (or `node (or a hostNetwork pod)`), `count`,
`first_seen`/`last_seen`, `blocked` and the DNS `rcodes`.

- `mockyard status` shows them per cluster (check `egress`, a warning; `--json` lists them).
- `yard.cluster("main").egress_attempts()` returns them in a test.
- The report is kept in `.mockyard/<env>/egress/<cluster>.json` and projected into the state
  folder as `clusters/<cluster>/egress` (event `cluster.egress` in the control journal) when
  the emulators run and the report changed.
- `egress.fail_tests: true`: the `yard` fixture fails a test that passed but produced new
  attempts, listing them.
- Switching `mode` needs no recreation: edit the topology and run `mockyard wire` (or `up`).

**Image pulls stay inside.** Every node pulls through the environment's registry proxy, which
sits on the runtime network (internal to these rules) and opens no connection itself: the
proxy's own records would list any (`outbound-connect`). On the legacy profile (containerd
1.6) a reference to a registry host the nodes have no `hosts.toml` directory for would still
go to the real registry; that attempt comes from the node, so the packet layer records it
(`node (or a hostNetwork pod)`) and `block` resets it. The configured hosts are proven at
every `up` by the registry canary.

**The harness's own components produce no egress** in a default environment: the reference
scenario's first release reports zero attempts (asserted in `tests/live/test_live_offline.py`;
`tests/live/test_live_egress.py` asserts the same for the harness pods of its environment).
One thing showed up and was fixed rather than allowlisted: the Istio ingress gateway's
istio-agent looked up `metadata.google.internal` (cloud-platform discovery) at start; istiod
and the gateway now get `CLOUD_PLATFORM=none`. Nothing else did: the emulators, the
stand-in, Argo Rollouts 1.8 and istiod. Jenkins (`examples/jenkins/mockyard.yaml`, idle for
3 minutes after `up`, no jobs run) reported zero attempts too: its update center and download
service are already disabled by its JVM options (docs/jenkins.md).

### Limits

- An allowlisted hostname is resolved in the node when the packet rules are applied (`up`,
  `wire`); a CDN that changes addresses later needs another `wire`, or allow its CIDR.
- A pod that asks the runtime's resolver (the network gateway) directly bypasses the DNS
  layer; the packet layer still records and, in `block`, rejects its connections.
- Source pods are mapped from their IPs when the report is collected (`status`,
  `egress_attempts()`, every CoreDNS restart); a pod deleted before the first collection
  shows as `unknown pod <ip>`.
- CoreDNS logs rotate at 10 MiB per pod (kubelet); entries older than the last rotation
  before a collection are lost. A query whose search expansion under the host's domain
  succeeded is reported under that full name; one whose dotted name only resolved through
  such an expansion is not reported (the absolute query is).
- Not run on Docker, or through the corporate middlebox. Jenkins was measured idle only;
  what jobs and plugins do at run time shows up in the report like any other workload.
