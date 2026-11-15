# PoC finding: `curl-oci` fetcher and append-layer images (M0 items 5 and 7)

Date: 2026-11-12. Code: `pocs/fetch/`. Local network only. The corporate middlebox has **not** been
tested yet. `pocs/fetch/run.sh` is the re-run for that.

## Questions

1. Can a small registry client built on the system `curl` pull every pinned image (Docker Hub,
   quay.io, ghcr.io) with anonymous tokens, platform selection, digest checks and resume, and
   write archives that Podman and Kind load without any pull?
2. Can images be derived by appending one layer in pure Python, with no container build?
   This covers the Python emulator base and Jenkins with plugins.

## Environment and versions

| Item | Version |
|---|---|
| Host | macOS arm64 (Darwin 27.0) |
| curl | `/usr/bin/curl` 8.7.1, `libcurl/8.7.1 (SecureTransport) LibreSSL/3.3.6`. In `curl -V`, the backend in parentheses is the non-default one, so the default is **LibreSSL** |
| Podman | client 6.1.4, server 5.8.2, applehv machine, rootful |
| Kind | v0.31.0 (`.tools/bin/kind-v0.31.0`) with `KIND_EXPERIMENTAL_PROVIDER=podman` |
| Node | kindest/node v1.31.14, containerd 2.2.0 in the node |
| Python | 3.13 (uv) and 3.15 (Homebrew). The PoC uses only the standard library |

## What was built

- `oci_pull.py` (~600 lines incl. CLI) is the registry client. Every HTTP request runs as its own
  `curl` process. Each blob or manifest is checked against its sha256 and size before it is
  renamed into `out/cache/blobs/sha256/<hex>`. Layers download 4 at a time.
  - It writes archives in 3 formats: `oci`, `docker`, and `both` (one tar holding both formats).
  - `--digest-names` adds `name@<index digest>` and `name@<platform digest>` names to the archive.
- `append_layer.py`: `derive` / `hello` / `find` (checks if a path is in an image, honours whiteouts).
- `jenkins_plugins.py`: stock Jenkins plus one layer of pinned `.jpi` files.
- `experiments/redirect_auth.py`: a local test of whether curl forwards credentials across redirects.
- `run.sh`: the corporate-network re-run. It reads `images.lock`, covers the small set by default
  (`--all` for every image), and prints PASS/FAIL per image. Other flags are `--cold`,
  `--podman-load`, `--platform`, and `--keep-archives`.

## Results per image (linux/arm64, cold cache, home network, 2026-11-12)

The digest column is the multi-platform index or Docker manifest list. That is the value pinned
in `images.lock`. Size is the compressed size of config plus layers for arm64. The "same ID"
column checks whether the image ID (config digest) matches an image that Podman had pulled itself
earlier on the same machine.

| Image | Registry / CDN host | Index digest | arm64 manifest | Size | Cold time | Same ID as runtime pull |
|---|---|---|---|---|---|---|
| nginx:1.27.5-alpine | Docker Hub / production.cloudfront.docker.com | `65645c7b…2a10` | `63ffc0d1…f7c4` | 20.8 MiB | 4.6 s | n/a (no prior pull) |
| quay.io/argoproj/argo-rollouts:v1.8.3 | quay.io / cdn01.quay.io | `2b7be18b…d28a` | `864d749d…c926` | 45.7 MiB | 8.2 s | yes (`acb3dc497f72`) |
| ghcr.io/astral-sh/uv:0.5.11 | ghcr.io / pkg-containers.githubusercontent.com | `0ac95760…2b85` | `c3e61d6a…f809` | 13.5 MiB | 2.9 s | n/a |
| python:3.12-slim-bookworm | Docker Hub | `935c3c5b…03df` | `df540bfd…a1b` | 42.9 MiB | 3.8 s | no: the tag has moved since the local pull (`a0938838407c`) |
| istio/pilot:1.25.5 | Docker Hub | `0d06b179…4bd7` | `a988a6f4…` | 69 MiB | 7.2 s | yes (`d26e8e903f5d`) |
| istio/proxyv2:1.25.5 | Docker Hub | `75e272cb…f0d` | `b49bce23…` | 89.9 MiB (47 MiB new, rest shared with pilot) | 6.4 s | yes (`59ee1f542c93`) |
| python:3.12-bookworm | Docker Hub | `4209fae0…6267` | `3dc01f34…904e` | 353.8 MiB | 8.3 s | n/a |
| jenkins/jenkins:2.426.1-lts-jdk17 | Docker Hub | `c2323612…666a` | `0c53e044…` | 274.6 MiB | 13.5 s | yes (`c2695ca3fefc`) |
| kindest/node:v1.31.14 | Docker Hub | `6f86cf50…aac2b` (the pinned digest) | `cb9072fa…27b5` | 355.8 MiB | 8.8 s | yes (`bb486a4c6748`) |

- **Full set:** 1223 MiB downloaded in 64 s of pull time (82 s wall time including archive writes
  and `podman load`). The command was `run.sh --all --cold --podman-load`, which ran PASS ×9, and
  every archive also loaded into Podman.
- **Warm cache, digest-pinned:** 0 bytes and 0 requests. All 4 small images finished in about 0.0 s.
- **Warm cache, tag only:** one manifest request plus a token request, about 1.7 s, 15 KiB.
- **linux/amd64:** selection was checked on nginx (`62223d64…`). The other images were not pulled
  for amd64.
- **Resume:** with `MYD_FETCH_TEST_INTERRUPT=2`, the first CDN transfer is cut after 2 s. The next
  attempt asked the registry again for a new redirect URL and resumed the CDN download with
  `curl -C -` at byte 4 241 596. The sha256 then verified.
- **What failed:** nothing on this network.

## Token, redirect and TLS findings

- **Anonymous Bearer flow works on all three registries.** The flow is: a 401 response carries
  `WWW-Authenticate: Bearer realm,service,scope`, then a GET on realm returns `token` or
  `access_token`.
  - Token endpoints seen: Docker Hub uses `auth.docker.io/token`, quay.io uses
    `quay.io/v2/auth`, and ghcr uses `ghcr.io/token`.
  - quay.io serves public manifests anonymously (200 with no token), so the flow is used only
    where a 401 comes back.
  - A Docker Hub token is valid for 300 s. The client re-authenticates on any 401, so long
    transfers survive expiry.
- **Index handling.** Attestation entries are skipped. They carry
  `vnd.docker.reference.type=attestation-manifest` and `unknown/unknown` platforms, and appear on
  Docker Hub library images, ghcr, and Jenkins.
  - quay.io and Istio serve Docker manifest lists. The other images serve OCI indexes.
  - Jenkins lists 3 real platforms and 3 attestations.
- **Blobs always redirect, on all three registries.** Docker Hub answers 307 to
  `production.cloudfront.docker.com`, quay.io answers 302 to `cdn01.quay.io`, and ghcr answers 307
  to `pkg-containers.githubusercontent.com`.
  - **A corporate allowlist needs these CDN hosts plus the registry and auth hosts.**
- **Redirect credential leak, verified locally with `experiments/redirect_auth.py`.** curl 8.7.1
  with `-L` does **not** forward the token in any of these forms:
  - `-H "Authorization: Bearer …"`
  - `--oauth2-bearer`
  - a header passed via `-K -` config
  - This holds when the redirect goes to another host, and also to the same host on another port.
  - The token is forwarded only with `--location-trusted`.
  - The client still follows redirects by hand: the token goes only to the registry, the CDN gets
    no auth header, and it does not depend on the curl version (curl before 7.58 did leak `-H`).
  - The token is passed to curl on stdin (`-K -`), never on argv, so it does not show up in `ps`.
- **Which trust store the system curl uses (macOS).**
  - The default backend is Apple's LibreSSL, with `CAfile: /etc/ssl/cert.pem`.
  - Even with `--cacert` (or `CURL_CA_BUNDLE`, or `SSL_CERT_FILE`) pointing at an unrelated
    self-signed CA, `registry-1.docker.io` still verified. Untrusted, self-signed and expired
    badssl.com hosts were still rejected (exit 60).
  - So Apple's curl falls back to the macOS keychain trust evaluation.
  - **Inference, not verified:** a corporate root CA installed in the System keychain is trusted
    by `/usr/bin/curl`. This cannot be tested without changing the machine's trust settings.
  - The SecureTransport backend (`CURL_SSL_BACKEND=secure-transport`) also works and uses the
    keychain directly. It is the fallback if the LibreSSL path does not pick up the corporate CA.
  - On Linux, the system curl uses the distro bundle, so the CA must be installed there.
- **httpx fallback with the OS trust store.**
  - Python's `ssl` (uv's python-build-standalone) does not read the keychain.
  - Options:
    - (a) the `truststore` package, `httpx.Client(verify=truststore.SSLContext(...))`. This is a
      new dependency, and the cleanest option.
    - (b) export the keychain to a PEM bundle with
      `security find-certificate -a -p /Library/Keychains/System.keychain
      /System/Library/Keychains/SystemRootCertificates.keychain > bundle.pem`, then pass
      `verify=bundle.pem`.
  - Neither was implemented.
- **Proxy:** curl honours these variables with no code: `https_proxy`/`HTTPS_PROXY`,
  `http_proxy` (lowercase only), `ALL_PROXY`, `NO_PROXY`. `~/.curlrc` is also honoured
  (the PoC does not pass `-q`). `run.sh` prints these variables with credentials masked.
- **User agent:** left at curl's default (`curl/8.7.1`), on purpose, because the middlebox
  favours curl. None of the registries cared about the user agent.
- **TLS failure path:** curl exits with 35/51/58/60/77/83… The client then makes a second probe
  with `-k` and no credentials, and prints the presented chain from `-w '%{certs}'`
  (`Subject:`/`Issuer:`) plus the fix. `run.sh` prints that block and exits 1.
  - Verified that `%{certs}` works with both backends here. The failure path itself was only
    exercised with badssl.com via curl, not through `run.sh`.

## Archive formats: what loads where

Tested with nginx (and the derived images) in cluster `myd-fetch-1`. Kind runs
`ctr --namespace=k8s.io images import --all-platforms --digests --snapshotter=overlayfs -`.

| Archive | `podman load -i` | `kind load image-archive` | Manifest digest kept |
|---|---|---|---|
| OCI layout tar, index.json with **one** single-platform manifest | ok | ok | yes (`63ffc0d1…` in both stores) |
| OCI layout tar, index.json with **several** name entries (same manifest) | **fails**: "more than one image in oci, choose an image" | ok | yes |
| docker-archive (`manifest.json`), gzip layers as fetched | ok | ok | no: containerd builds a new Docker v2 manifest (`8fb19857…`) |
| docker-archive, layers decompressed | ok | ok | no; the archive is 2.3× larger |
| **combined** (`oci-layout` + `index.json` + `manifest.json`, shared blobs) | ok (falls back to docker-archive when index.json has several entries) | ok (uses index.json) | yes in containerd |
| OCI tar whose index.json is the **original multi-platform index** with only arm64 blobs | ok | **fails**: `ctr: content digest sha256:62223d…: not found` (because of `--all-platforms`) | n/a |

**Conclusion:** write the combined format, with index.json pointing at the single platform
manifest. Never ship a partial multi-platform index to Kind.

**Image references in pods.** No `Pulling` event appeared anywhere in the cluster. Each case
showed only "already present on machine" or `ErrImageNeverPull`:

| Pod image reference | Archive names = tag only | Archive also has `name@index` and `name@platform` |
|---|---|---|
| `nginx:1.27.5-alpine` (short), IfNotPresent | runs | runs |
| `docker.io/library/nginx:1.27.5-alpine`, Never | runs | runs |
| `docker.io/library/nginx@sha256:<platform>`, Never | ErrImageNeverPull | **runs** |
| `docker.io/library/nginx@sha256:<index>` (the pinned digest), Never | ErrImageNeverPull | **runs** |
| `…:1.27.5-alpine@sha256:<index>`, IfNotPresent | ErrImageNeverPull (with Never) | **runs** |

- Containerd/CRI resolves a digest reference by an image record named `repo@digest`. `ctr import`
  creates such a record only when the archive names it (via the `io.containerd.image.name`
  annotation on extra index.json entries).
- **So digest-pinned pod specs can start offline**, as long as the fetcher adds those names. This
  is stronger than the plan's "side-loaded by tag".
- It works for the index digest too, even though the stored target is the platform manifest.

**Kind node image.**
- The image fetched by digest loaded into Podman in 0.6 s. `kind create cluster --image
  localhost/myd-fetch/kindest-node:v1.31.14` logged `Image: … present locally` and did not pull.
  The cluster was Ready in 45 s.
- Kind's Podman provider checks local presence first. **Use a tag reference.**
- After `podman load` of a single-platform archive, Podman records only the platform manifest
  digest (plus a converted-manifest digest). It does not record the index digest. Shown with
  nginx:
  - `podman image exists name@sha256:<index>` returns false
  - `name@sha256:<platform>` returns true
  - So `--image kindest/node:v1.31.14@sha256:6f86…` (the plan's pinned form) would make Kind pull.
- On the PoC machine `kindest/node` looked present by its index digest only because an earlier real
  pull had recorded it. Don't take that as proof that the digest form works.
- Recommendation: pin the index digest in the lock, verify it at fetch time, and pass Kind a tag
  such as `localhost/mockyard/kindest-node:v1.31.14`.

Side note: `kind get clusters` fails with Podman 5.8 (template error
`cannot index slice/array with type string`). `kind delete cluster --name` works.

## Append-layer findings

- **Python base.** `append_layer.py hello python:3.12-slim-bookworm` adds a 10 KiB layer: a script
  in `/opt/app` and a package dir in `/opt/app/lib`. It also sets Entrypoint, Cmd, Env
  (`PYTHONPATH`) and WorkingDir.
  - It ran in Podman (`hello appended-layer …`, args override Cmd) and as pods in Kind, by tag
    with `Never` and by digest with `IfNotPresent`. No pulls.
  - Rebuilding gives the same manifest digest (`ed89bd97…`), so it is reproducible.
- **Python bookworm base.** The same derivation on `python:3.12-bookworm` also ran.
- **Constraints observed:**
  - **Layer media type** must match the base manifest type. OCI uses
    `application/vnd.oci.image.layer.v1.tar+gzip`; Docker v2 uses
    `application/vnd.docker.image.rootfs.diff.tar.gzip`. All Python and Jenkins bases here are OCI.
  - **Digests:** `diff_id` is the sha256 of the uncompressed tar; the manifest digest is that of
    the gzip. Gzip must use `mtime=0` and an empty filename to be reproducible.
  - **Config:** `history` needs one non-`empty_layer` entry per layer. Setting Entrypoint resets
    Cmd (Docker semantics).
  - **Tar entries:**
    - Sort them, and fix mtime (`SOURCE_DATE_EPOCH`, default 0; Podman then shows "56 years ago").
    - Use numeric uid/gid with no uname/gname, and normalised modes.
    - **A directory entry overrides the base's metadata** for that directory. The PoC emits
      parents as root 0755, which changed `/opt`'s mtime to 1970. Production should copy existing
      parent metadata from the base, or omit existing parents.
    - Symlinks and hardlinks are not handled in the PoC.
  - Gzip is fine. Uncompressed layers also load, but are bigger. zstd was not tested.
- **git / curl in the bases** (via `find`, then confirmed by running):

| | `/usr/bin/git` | `/usr/lib/git-core/git-http-backend` | `/usr/bin/curl` | kubectl/kustomize |
|---|---|---|---|---|
| python:3.12-slim-bookworm | absent | absent | absent | absent |
| python:3.12-bookworm | git 2.39.5 | present, 0755 | curl 7.88.1 | absent |

  Use **python:3.12-bookworm** as the emulator base: it has git and git-http-backend with no
  apt step.
- **kubectl and kustomize** can be added as layers. Fetch them with the same curl path:
  - kubectl: `https://dl.k8s.io/release/vX.Y.Z/bin/linux/arm64/kubectl`, with sha256 from
    `…/kubectl.sha256`.
  - kustomize: the GitHub release tarball `kustomize_vX_linux_arm64.tar.gz`, with sha256 from the
    release `checksums.txt`. Extract it in Python.
  - Each gets mode 0755 in `/usr/local/bin`. This is the same `derive()` call with two entries.
    Not executed here.
- **Jenkins = stock image + plugin layer: implemented and verified, not just assessed.**
  - What it did:
    - Read the previous harness's `images/jenkins/plugins.txt` (36 pins, already the full closure).
    - Took sha256 per version from `https://updates.jenkins.io/current/plugin-versions.json`
      (24 MB, base64 sha256). All 36 pins have one.
    - Downloaded each from `https://updates.jenkins.io/download/plugins/<n>/<v>/<n>.hpi` (302 to
      `get.jenkins.io`, then to a mirror), verified it, and wrote
      `/usr/share/jenkins/ref/plugins/<n>.jpi`, owned 1000:0, 0644. That is a 36 MB layer.
  - Result: Jenkins 2.426.1 started from that image under Podman (`runSetupWizard=false`) and
    reported "fully up and running". The plugin manager listed 38 plugins, all active, with zero
    "Failed Loading plugin" lines.
  - Notes:
    - The download took 2 min 43 s, sequentially; the mirror is slow. Production should download
      in parallel and cache.
    - `get.jenkins.io/…/x.hpi.sha256` returns 404, so checksums must come from
      plugin-versions.json, or from update-center.json (latest versions only).
    - Dependency resolution is not done: the list must be the closure.
    - The image's `REF=/usr/share/jenkins/ref` is owned 1000:0. `jenkins-plugin-cli` lives at
      `/usr/bin/jenkins-plugin-cli`, but is not needed.
    - The Jenkins Kind pod run was not done (Podman only).

## Recommendation

**Make `curl-oci` the default image source** once `run.sh --all` passes on the corporate
network. Keep `runtime` (host pull + save) as the fallback.
- Locally it pulled every pinned image from all three registries.
- It produced Kind-loadable archives that are byte-identical to runtime pulls (same image IDs).
- Warm runs are offline and take 0 s.
- It gives a single choke point for the trust store and proxy.
- The plan says `curl-oci` becomes default "only if its PoC pulls every pinned image through the
  middlebox". That condition is still **unverified**. Until it is checked, ship it as opt-in.

**What the production module needs beyond the PoC.** Estimate about 1200–1500 lines plus tests,
of which the client is about 700:
- a lock file format and a `verify` command; offline mode (no tag resolution)
- parallel layer fetch with a global concurrency limit; cache garbage collection; a file lock for
  concurrent runs
- Basic-auth/credential-helper support for private mirrors (unneeded for public images)
- registry mirror rewriting (e.g. `docker.io` to a corporate Artifactory)
- the combined archive writer with digest names
- streaming `kind load` (pipe the tar into `ctr import` per node, with no temp archive)
- `derive()` with base-metadata-aware parents, symlink support, and a binary-from-URL layer
  helper (kubectl, kustomize, plugins)
- a doctor check for TLS issuer and proxy env; structured progress output
- tests against a local `registry:2`-style fake. That can be an in-process Python HTTP server: no
  new dependency.

**Unverified:**
- behaviour through the real middlebox
- the keychain-installed corporate CA (inferred)
- amd64 pulls beyond nginx
- the Jenkins image as a Kind pod
- kubectl/kustomize layers
- zstd layers
- registries other than the three tested

## Re-run

```
pocs/fetch/run.sh                       # small set, warm cache
pocs/fetch/run.sh --all --cold --podman-load
python3 pocs/fetch/experiments/redirect_auth.py
python3 pocs/fetch/append_layer.py hello python:3.12-slim-bookworm localhost/x/hello:1 --format both --digest-names --out pocs/fetch/out/hello.tar
python3 pocs/fetch/jenkins_plugins.py path/to/plugins.txt localhost/x/jenkins:1 --out pocs/fetch/out/jenkins.tar
```
The cluster steps (Kind load and pod checks) were run by hand and are not scripted in `run.sh`.
