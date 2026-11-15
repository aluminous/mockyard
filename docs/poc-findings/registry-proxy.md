# PoC finding: a read-only registry proxy instead of side-loading

Date: 2026-11-14. Code: `pocs/registry-proxy/` (`proxy.py`, `run.py`). Run:
`uv run pocs/registry-proxy/run.py` (both profiles, one cluster at a time, about 2.5 minutes),
`--profile modern --measure` for the speed/disk/export numbers (about 3 minutes). Exit 0 on
success; everything is named `my-poc-reg-*` or labelled `mockyard-poc=registry-proxy` and is
deleted on exit. Last runs: 39/39 checks (both profiles, `out/run1.log`) and 22/22 checks
(modern + measure, `out/run-measure.log`). `out/podman-before.txt` and `out/podman-after.txt`
are identical.

## Question

Can the Kind nodes pull every image from a proxy on the host side instead of having images
side-loaded? The proxy would serve (a) pinned images from the fetch cache, (b) images from the
host's Podman store on demand, and (c) refuse and record everything else. Nodes must never
reach a real registry, must need no CA, and offline bundles must keep working.

## Versions

| Item | modern | legacy |
|---|---|---|
| Kind | v0.31.0 (`.tools/bin/kind-v0.31.0`) | v0.17.0 (`.tools/bin/kind-v0.17.0`) |
| Node image | `kindest/node:v1.31.14@sha256:6f86cf50…` (local tag `localhost/mockyard/kindest-node:v1.31.14`) | `kindest/node:v1.21.14@sha256:9d9eb5fb…` (`localhost/mockyard/kindest-node:v1.21.14`) |
| containerd in the node | **2.2.0** (v2 config format, migrated in memory) | **1.6.9** |
| Registry config shipped by the node | `config_path = '/etc/containerd/certs.d:/etc/docker/certs.d'` (default), no `certs.d` directory | `config_path = ""` plus the legacy `registry.mirrors."k8s.gcr.io"` block |
| Layer discard | `discard_unpacked_layers = true` | (same Kind default) |

Podman client 6.1.4 (brew), server 5.8.2, rootful applehv machine (5 CPUs, 9.8 GiB, Fedora
CoreOS). Proxy: Python 3.12.13 in `docker.io/library/python:3.12-slim-bookworm`, standard
library only. That image was already in the Podman store, and it is the pinned emulator base.
No Docker was available, so nothing was tested with Docker.

Nothing new was pulled on the host. Alpine (`docker.io/library/alpine:3`, already in the store)
is the base of the test app. Exploration did cause three small upstream fetches *into
throwaway nodes*, which is exactly the failure mode this PoC documents:
- `busybox:1.36` (2 MB) from Docker Hub, while testing a mirror without `server`.
- `python:3.12-alpine` (the pinned digest) twice from Docker Hub, on containerd 1.6 while
  `_default` was being ignored.

Each legacy run of `run.py` also makes one 404 request to `public.ecr.aws`. This is
deliberate: it shows that an unlisted registry host bypasses the proxy on containerd 1.6.

## 1. Mirror configuration

**Working configuration (both generations).** One `hosts.toml` points both the mirror and the
`server` at the proxy:

```toml
server = "http://my-poc-reg-proxy:5000"
[host."http://my-poc-reg-proxy:5000"]
  capabilities = ["pull", "resolve"]
```

- **Plain HTTP works with no CA and no `insecure` setting.** The scheme in the URL is enough.
- **`ns`.** containerd adds `?ns=<registry host>` to every request (`ns=docker.io`, `quay.io`,
  `localhost`, `registry.corp.example`). This is how the proxy knows which registry a
  repository name belongs to. It holds for the `server` as well, because the server differs
  from the upstream host.
- **What a 404 does:**

  | Configuration | Result on a 404 |
  |---|---|
  | Mirror `[host]` only, no `server` | **containerd falls back to the real registry.** On a 404 for `busybox:1.36` it pulled the image from `registry-1.docker.io`. The proxy was asked first for every blob and answered 404 each time. Journal: `trying next host after status: 404` (proxy), then `host=registry-1.docker.io`. |
  | `server` = the proxy (with or without the `[host]` tree) | No fallback. The journal shows only `fetch failed after status: 404 Not Found host="my-poc-reg-proxy:5000"`. With both `server` and `[host]` naming the proxy, it is asked twice. |
  | A 500 from the proxy | containerd retried the HEAD four times, then failed. No fallback with `server` set. |

  An undeclared pull fails in 0.08-0.13 s. A pod with an undeclared image reached
  `ErrImagePull` 0.7-1.1 s after `kubectl apply` on modern and 2.3 s on legacy.

**Modern (containerd 2.2).**
- **`_default/hosts.toml` works.** Every registry host goes to the proxy: `docker.io`,
  `quay.io`, `localhost`, and the made-up `registry.corp.example`.
- **A `server`-only file is enough.** A file with only `server = "http://…"` gave one request
  and no fallback.
- **No containerd patch and no restart are needed.** Kind's default `config_path` already
  includes `/etc/containerd/certs.d`, and `hosts.toml` is read on every pull.
- **How it was applied:** a Kind `extraMounts` of a host folder (read-only) at
  `/etc/containerd/certs.d`. Editing the host file changed the next pull's routing; `--measure`
  uses this to switch to the host-process proxy.

**Legacy (containerd 1.6.9).**
- **`_default` is not supported.** With only `_default/hosts.toml`, pulls went straight to
  Docker Hub (and `localhost/...` to `http://localhost:80`). There is no error and no warning.
- **One directory per registry host is needed**: `certs.d/docker.io/hosts.toml`,
  `certs.d/quay.io/…`, `certs.d/localhost/…`, `certs.d/registry.corp.example/…`.
- **Undeclared hosts bypass the proxy.** A host with no directory goes to the real registry.
  `public.ecr.aws/...` was fetched directly, and the journal shows `host=public.ecr.aws`.
- **A `server`-only `hosts.toml` is rejected, silently.** containerd 1.6 logs `failed to
  decode hosts.toml: invalid host tree` and then **pulls from upstream**. The `[host."…"]`
  table is required.
- **`config_path` must be patched in**, and it cannot coexist with the node image's
  `registry.mirrors` block. Applied at create time (verified in `run.py`, no restart needed):
  ```yaml
  containerdConfigPatches:
  - |
    [plugins."io.containerd.grpc.v1.cri".registry]
      config_path = "/etc/containerd/certs.d"
  containerdConfigPatchesJSON6902:
  - '[{"op": "remove", "path": "/plugins/io.containerd.grpc.v1.cri/registry/mirrors"}]'
  ```
  The patch removes the `k8s.gcr.io -> registry.k8s.io` mirror. Nothing needs it: the node's
  own images are baked in. The same `extraMounts` delivers the directories.
- **New directories are picked up without a restart.** During exploration, directories created
  after containerd started were used by the next pull.

**References tested on both generations** (all through the proxy, `run.py` "reference matrix"):

| Reference | Result |
|---|---|
| short name by tag: `python:3.12-alpine` | pulled (0.37 s) |
| by index digest and by platform-manifest digest: `docker.io/library/python@sha256:…` | pulled |
| `quay.io/argoproj/argo-rollouts:v1.8.3` | pulled |
| `localhost/mockyard/emulators:0.0.1-…` (derived image in the fetch cache) | pulled |
| `localhost/poc-app:dev` (Podman store) | pulled |
| `registry.corp.example/team/app:1.2.3` (local build, direct or mapped) | pulled |
| undeclared tag, undeclared digest of a declared repo, undeclared corp-registry image | 404, recorded, no fallback |

## 2. The proxy

`proxy.py` is about 380 lines of standard-library Python (`ThreadingHTTPServer`, HTTP/1.1).

**API.** It implements:
- `GET /v2/`;
- `GET`/`HEAD` of manifests by tag or digest;
- `GET`/`HEAD` of blobs, with `Range` support (206) and `sendfile`.

Every response carries `Content-Type` (the manifest's own `mediaType`) and
`Docker-Content-Digest`. containerd used HEAD and GET on manifests and blobs, and never sent a
`Range` in any run. It would only send one to resume an interrupted transfer.

**a. Pinned images from the fetch cache, with no copies.**
- **Config:** the proxy is given `{ref: digest}` from the topology's lock, plus the derived
  emulator tag from `index.json` `refs`. Mockyard would pass the inventory.
- **Tags** resolve to the locked digest. That is the index for multi-arch images, served as
  cached; containerd picks `linux/arm64` itself.
- **Digests** are served only when they are in the closure of a declared image: the index,
  its manifests, configs and layers that are present in the cache.
- **Files:** blobs are read in place from `.tools/cache/blobs/sha256/<hex>`, mounted read-only.
- **Bundles:** offline bundles fill exactly this directory, so nothing changes for them.

**b. Local images from the Podman store.**
- **Socket:** the rootful Podman API socket inside the VM is `/run/podman/podman.sock`. The
  proxy container mounts it, and needs `--security-opt label=disable`: SELinux on Fedora CoreOS
  denied the connect with `EACCES` until then.
- **Per request:** `GET /v4.0.0/libpod/images/<name>/json` gives the current image ID. Only a
  new ID triggers `GET /v4.0.0/libpod/images/<id>/get?format=docker-archive`.
- **Conversion:** the archive is read as a stream. Each member is hashed while it is written
  into the store. The config digest must equal the image ID (checked). The layers stay
  uncompressed tars (`application/vnd.oci.image.layer.v1.tar`, digest = diff_id), and an OCI
  manifest is written over them. The result is memoised by image ID.
- **containerd accepts these images:**
  - it checks diff_ids on unpack, and the export reproduced them exactly;
  - the image ID in the node (`crictl images`) equals the Podman image ID.

| Local image | Cost |
|---|---|
| tiny app, 9 MB | first request 0.054 s export, pull 0.16-0.25 s; unchanged image: one inspect, **0.001-0.002 s**, pull 0.01-0.1 s |
| ~300 MB (309 MB, one incompressible 300 MB layer), build 3.0 s | export 1.08 s (about 285 MB/s), first pull 1.58 s, unchanged pull 0.10 s |
| same + one small layer on top | export **0.99 s again**: the Podman API has no per-layer export, so every new image ID costs a full export of the whole image |
| host-side `podman save -o` of the 300 MB image (the alternative design) | 1.44 s, *before* any indexing, and the file lands on the macOS disk through the VM share |

Three parallel pulls of a new local image caused one export (per-image-ID lock).

**Host-side export step instead of the socket.** A step such as `mockyard image sync` would run
`podman save` for changed local images into the cache directory:
- it is about as fast (1.44 s vs 1.08 s for 300 MB);
- it keeps the socket out of any container;
- but the developer would have to run it after each `podman build`, which brings back the load
  step this design removes.

So the socket is chosen, mounted only when the topology declares local images.

**Docker (not tested).**
- The socket is `/var/run/docker.sock` in the Docker VM.
- `GET /images/{name}/get` exists.
- With the classic store it returns a docker-archive with uncompressed layers, which is the
  same as here.
- With the containerd image store (Docker 25+), `docker save` writes an OCI layout whose
  layers may be compressed, and the image ID is the manifest digest, not the config digest.
- The converter would therefore read `index.json` when present and serve blobs as they are,
  and key the memo on whatever inspect calls `Id`.
- Kind's `kind` network has DNS by container name on Docker too.

**c. Everything else.**
- **Response:** a 404 with an empty body.
- **Record:** one JSON line per request:
  `{"event":"request","image":"docker.io/library/nginx:1.27","node":"my-poc-reg-m-control-plane","ns":"docker.io","status":404,"undeclared":true,...}`.
- **Node name:** the proxy sees the node IP. Podman's DNS (aardvark) answers PTR queries, and
  `socket.gethostbyaddr` from the proxy returned the node name. In the PoC the name comes from
  a map in the config.
- **Pod:** the proxy cannot see the pod. The kubelet's `Failed` event names it ("Failed to pull
  image "docker.io/library/nginx:1.27": … not found"). Joining that event on node, image and
  time gave:
  `pod default/undeclared-… asked for image docker.io/library/nginx:1.27, which is not declared`.
  That is the line Mockyard can show in `status`.

**Where it runs.**

| | Container on the environment network | Process on the macOS host |
|---|---|---|
| Reachability | by name (`my-poc-reg-proxy`) through aardvark, like the nodes | `host.containers.internal` (192.168.127.254, written into each node's `/etc/hosts` by Podman), proxy bound to 127.0.0.1:5001 |
| Largest blob (40.4 MB proxyv2 layer), curl from the node | **13 ms (about 3 GB/s)** | 210 ms (about 190 MB/s, through gvproxy) |
| proxyv2 1.25.5 full pull | 0.57 s | 0.85 s |
| Lifecycle | created and removed with the environment, like the nodes | a long-lived host process that `mockyard` must supervise |
| Image | an image already in the store; nothing is pulled at that moment | none |

**Recommendation: run it as a container on the environment's network**, one per environment.
- **Image:** the emulator image. It is derived from cached inputs and contains the `mockyard`
  package, so the proxy is `python -m mockyard....` with no code mount. It needs one
  `podman load` of the cached archive (no network) before the clusters exist.
- **Mounts:**
  - the cache, read-only;
  - a writable store for converted local images (e.g. `.tools/cache/local/`);
  - the Podman socket, only when local images are declared.

## 3. Local image loop (both profiles)

Test app: `FROM alpine:3`, `COPY version /version`, `CMD cat /version; sleep`. Timings from the
modern run; legacy was within 0.1 s of them.

| Step | Result |
|---|---|
| `podman build -t localhost/poc-app:dev` | 0.35-0.41 s |
| Deployment `imagePullPolicy: Always` | runs v1 |
| rebuild v2 + `kubectl rollout restart` -> Ready | **1.4-1.5 s**, runs v2 (the export happens inside the pull) |
| `rollout restart` with no rebuild | 0.9 s; the proxy did one inspect (0.002 s) and no export |
| digest pin: HEAD the tag through the proxy (gives the manifest digest), `kubectl set image app=localhost/poc-app@sha256:<d>` | rollout 1.0 s, runs v3; works with `IfNotPresent`, independent of pull policy |
| `IfNotPresent` + moving tag: rebuild, `rollout restart` | **keeps running the old build** (v2 before and after): the node has the tag and never asks |
| production name, built as `registry.corp.example/team/app:1.2.3` and declared as local | runs it |
| production name mapped `registry.corp.example/team/app:1.2.3 -> localhost/poc-app:dev` | runs the `localhost/poc-app:dev` build under the production name |

The digest is deterministic (config + uncompressed layers + a fixed manifest serialisation).
Mockyard can therefore compute it host-side, or ask the proxy with a HEAD request.

## 4. Speed and disk versus side-loading

Topology: `examples/reference/mockyard-single.yaml`. Images:
- `python:3.12-alpine`, `istio/pilot:1.25.5`, `istio/proxyv2:1.25.5` and
  `argo-rollouts:v1.8.3`, from its lock;
- the emulator image `localhost/mockyard/emulators:0.0.1-a958823e981f`, the tag the last `up`
  loaded.

**Method.** I approximated the lazy case with `crictl pull` in the node. I did not deploy
Mockyard's components. For the side-load case I ran `kind load image-archive` of the same
archives plus Mockyard's layer prune, in the same cluster.

| | Time | Notes |
|---|---|---|
| `up --timings` baseline (`.mockyard/reference-solo/timings/up-20261114T021243335195Z.json`) | `preload` **7.16 s** | kind loads 0.69 + 1.44 + 1.24 + 0.89 + 1.58 s, prunes 0.16-0.21 s each |
| side-load in the PoC cluster (5 `kind load` + prunes) | 5.97 s | per image 0.49-1.59 s |
| proxy, serial pulls (kubelet's default `serializeImagePulls`) | **3.21 s** | 0.35 / 0.89 / 0.57 / 0.41 / 0.99 s |
| proxy, 5 pulls in parallel | **1.57 s** wall | |

**Effect on `up`.**
- The `preload` phase (about 7 s on the critical path) disappears.
- Pulls happen when each component's pods are scheduled, overlapping the Helm installs. This
  adds at most about 1 s per image to a component's own wait, and less if the images are warmed
  in parallel right after the node is Ready.
- I did not measure an end-to-end `up` with the proxy, because the components were not
  deployed.

**Throughput.** The largest blob (40.4 MB) took 13 ms from the container proxy, out of the page
cache through the VM's virtiofs share. A whole image is bounded by containerd's unpack, not by
the proxy: about 0.6 s for proxyv2 (94 MB).

**Disk** (`du -sxm` of containerd's content store and overlayfs snapshots in the node):

| State | Content store | Snapshots |
|---|---|---|
| fresh node | 414 MB (the node image's baked layer blobs) | 1028 MB |
| after side-load + prune | 1 MB (the prune also drops the baked blobs) | 1415 MB |
| same images pulled through the proxy | 72 MB | 1415 MB |

- **The unpacked size is identical** either way.
- **A pull keeps no layer blobs.** With `discard_unpacked_layers = true`, a fresh node that
  pulled the five images kept **0** new layer blobs, checked per image.
- **The 72 MB left in the measure run.** That run pulled the images again right after
  `crictl rmi`, while the snapshots probably still existed: the unpack is then skipped, so
  nothing is discarded. 72 MB matches the pilot image. This is a likely explanation, not
  verified.
- **Keep the prune.** The one-time prune of the node image's own 412 MiB of baked blobs is
  independent of the proxy and should stay.

## 5. Hermeticity and offline

- **The proxy makes no outbound connection.** An audit hook on `socket.connect` logged every
  connect it made. Across all runs the only address was `/run/podman/podman.sock` (26 connects
  in the two-profile run, 18 in the measure run). It never resolves or contacts a registry:
  everything comes from the cache or the store.
- **With `server` pointing at the proxy, containerd itself never contacted a registry.** The
  containerd journal listed only `host="my-poc-reg-proxy:5000"` in both profiles. The one
  exception is legacy hosts with no directory (below).
- **Offline:**
  - the proxy only reads the cache, which `bundle import` fills;
  - the node image is still loaded through Podman as today;
  - nodes need no internet.

  I did not test with the host's network actually switched off. That is the remaining gap. It
  is mitigated by the connect log and by the fact that the cache-reading path makes no request.
- **Egress report/block (`docs/offline.md`).** The proxy sits on the runtime network, whose
  subnets are already internal to the egress rules, so its traffic is neither reported nor
  blocked. The node's own traffic goes through the `MOCKYARD-EGRESS` chain on `OUTPUT`, so on
  **legacy**, a pull from an unlisted registry host (one that goes upstream) is:
  - reported as an egress attempt from the node in `report` mode;
  - reset in `block` mode.

  That is the safety net for containerd 1.6's missing `_default`.
- **`Pulling` check.** Every pull through the proxy creates a normal `Pulling` event: 7 in each
  local-loop run. The `image-pulls` failure in `status` must be replaced by the proxy's
  `undeclared` records (joined with `Failed` events for the pod name). A `Pulling` event is no
  longer a violation.

## 6. Risks

- **Silent bypass on the legacy engine.** containerd 1.6 ignores `_default`, and turns a
  malformed `hosts.toml` into a direct upstream pull with only an error line in its journal.
  Mitigation:
  - write a directory for every registry host in the inventory, plus a fixed list of common
    public registries;
  - keep the egress rules on;
  - at `up`, have every node pull a canary reference (e.g. `<host>/mockyard-canary:0`) for
    each configured host and require the proxy to log it.
- **A full export per new image ID.** Each rebuilt local image costs one export of the whole
  image: 1 s for 300 MB, roughly 3-4 s per GB at the measured rate. Pods wait for that inside
  their pull. Two consequences:
  - very large application images make the first pull after a rebuild slow;
  - the store grows by a full copy per rebuild, and needs a cleanup by image ID (keep the
    current one).
- **The socket is root in the VM.** The rootful Podman socket in a container means full control
  of the Podman machine for anything that compromises the proxy, and it needs
  `label=disable`. Mitigations:
  - mount it only when local images are declared;
  - the proxy issues only `GET …/json` and `GET …/get`; a filtering socket relay would enforce
    that;
  - the proxy listens only on the environment network, with no published port.

  The host-side export alternative avoids the socket at the cost of an explicit step.
- **The proxy becomes a runtime dependency of every pod start.** Image garbage collection is
  benign: the kubelet GCs images above 85 % disk, which today would break side-loaded images,
  and the proxy simply serves them again. A containerd restart is also benign: pods start from
  snapshots, and the image list was intact after a restart. But if the proxy container is gone,
  any new pull fails. `status` must check it, and `up` on a running environment must recreate
  it.
- **Concurrent pulls.** Parallel pulls of five images and three parallel pulls of the same
  local image all worked. The latter caused one export. `ThreadingHTTPServer` with `sendfile`
  is enough for one environment; not stress-tested with three clusters.
- **Images baked into the node image** (kube components, kindnetd, CoreDNS, pause,
  local-path) are not in the fetch cache. If one were garbage-collected or asked for with
  `Always`, the proxy would 404 it. Two options:
  - declare them through the node image's image list;
  - accept the risk, since kubelet does not GC images in use and the sandbox image is pinned.
- **Upstream `imagePullPolicy: Always` (Argo Rollouts) now works** (one HEAD per start). The
  in-memory rewrite to `IfNotPresent` becomes optional but stays harmless.
- **Not verified:** Docker; the host network actually switched off; three-cluster load;
  `mockyard up` end-to-end with the proxy; amd64 nodes.

## Recommendation for the real implementation

1. **Proxy.** One container per environment, named `<env>-registry`, on the environment's
   runtime network, running `python -m mockyard.<registry module>` from the emulator image
   (loaded into Podman from the cache, no pull).
   - **Mounts:** the cache read-only; a writable `local/` store; the Podman socket only when
     local images are declared.
   - **Configuration:** written by `up` from the inventory (ref -> locked digest, derived
     images, local mappings) and re-read on change, so `up`/`wire` on a running environment
     only rewrite the file.
2. **Nodes** (both via a host folder `.mockyard/<env>/certs.d` mounted read-only at
   `/etc/containerd/certs.d`).
   - **Modern:** `_default/hosts.toml` with `server` and `[host]` = proxy. No patch, no
     restart.
   - **Legacy:** the `config_path` merge patch plus the JSON6902 removal of `registry.mirrors`
     at create time, and one directory per registry host (the inventory's hosts plus the
     common public ones). Egress rules are the backstop.
   - **Both:** a canary pull per configured host at `up`.
3. **`mockyard.yaml`.** Pinned images stay under `images:`. Local images get their own list:
   ```yaml
   local_images:
     - ref: registry.corp.example/team/app:1.2.3   # what the manifests say
       from: localhost/app:dev                      # what `podman build -t` produced; default: ref
   ```
   Undeclared local names are not served, so the developer's unrelated store contents (e.g.
   `debian:bookworm`) cannot mask an undeclared image.
4. **What replaces `kind load`.** Nothing on the critical path. Optionally, a parallel warm-up
   pull per node right after Ready, overlapping the CoreDNS phase.
   - Keep the one-time prune of the node image's baked layer blobs. Pulled images need no
     prune (`discard_unpacked_layers`).
   - The node image itself is still loaded into Podman as today.
5. **`status`.** Drop `Pulling` as a violation. Report the proxy's `undeclared` records joined
   with kubelet `Failed` events ("pod X asked for image Y, which is not declared"), plus proxy
   liveness.
6. **Developer loop.** `podman build -t <from>` then `kubectl rollout restart` (with
   `imagePullPolicy: Always`). Or `mockyard` offers `mockyard image roll <ref>`, which HEADs
   the proxy and sets `name@sha256:<digest>`, independent of pull policy. With `IfNotPresent`
   and a moving tag the old build keeps running; `status` should warn when a declared local
   image is referenced that way.
7. **Migration order** (each step keeps offline bundles and both profiles working):
   1. Ship the proxy and the `certs.d` mount for **modern**, with side-loading still on. The
      proxy only answers what was not preloaded, and `Pulling` stays reported but not fatal.
   2. Add `local_images` (new capability, socket mount).
   3. Turn off preload on modern, switch `status` to the undeclared records, and remove the
      `Always` rewrite.
   4. Add the **legacy** config patch, per-host directories and canary, and turn off preload
      there.
   5. Remove the `kind load` path and the per-image archives. The archive writer stays for
      `image pull --out` and `--load podman`.
