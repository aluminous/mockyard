# Fetcher, lock, bundles and image recipes (`mockyard.fetch`)

Every byte Mockyard needs from outside (container images, Kind and tool binaries, Helm charts,
Jenkins plugins, Python wheels) comes through one host-side fetcher built on the **system
`curl`**; the one exception is the GHES emulator's `source:` repositories, which the host's
own `git` fetches into the same cache ("Git sources" below). Each artifact is verified against a pinned sha256, stored in a content-addressed
cache. Kind nodes get images only from that cache, served by the environment's read-only
registry proxy, which reads the cache's blobs in place (docs/topology.md, "Images and the
registry proxy"); they never reach a real registry. No
container build runs on developer machines. Images that Mockyard needs to change (the emulator image, Jenkins with plugins) are
derived from cached base images by appending layers in pure Python. The same cache, exported
as one tar, is the offline bundle for airgapped machines.

Background and measurements: `docs/poc-findings/fetch.md`.

## Commands

```
mockyard fetch [--lock FILE | -f TOPOLOGY] [--platform linux/arm64,...] [--offline] [--only images|files]
mockyard fetch --doctor [--lock FILE] [--export-ca corp-ca.pem]
mockyard lock update [--lock FILE | -f TOPOLOGY] [--platform ...] [--refresh] [--uv-lock uv.lock] [--no-recipes]
mockyard lock jenkins-plugins [--lock FILE | -f TOPOLOGY] [--json]   # the plugin closure as a tree, offline
mockyard lock verify [--lock FILE | -f TOPOLOGY] [--platform ...] [--quick]
mockyard bundle export (--lock FILE | -f TOPOLOGY) -o bundle.tar [--platform ...] [--host-platform ...]
mockyard bundle import bundle.tar [--lock-out FILE | -f TOPOLOGY]   # verify, then add to the cache
mockyard bundle verify bundle.tar [-f TOPOLOGY]                      # verify only, writes nothing
mockyard image build emulators|jenkins [--platform ...] [--load podman|docker]
mockyard image pull REF [--platform ...] [--out FILE] [--digest-names]
```

**With `-f <topology>`** the commands work on exactly what `mockyard up` needs for that
topology (the inventory, docs/offline.md), the lock is `<topology>.lock.yaml` next to the
topology file unless `--lock` is given, and the workspace (cache) is the topology's folder
unless `--workspace` is given, as for `up`. `lock update -f` also records the derived images'
digests; `bundle verify -f` reports what is missing or stale for the topology as it is now.
This is the workflow for airgapped machines: docs/offline.md.

With `-f`, the commands also cover the GHES `source:` repositories of the topology's
`emulators.config` (docs/ghes.md, "Seeding from a source repository"): `lock update -f`
resolves their refs, `fetch -f` fetches them (and moves unpinned branches to the source's
tip), `lock verify -f` checks their cached bundles, `bundle export -f` / `import` carry them.

All of them accept `--json`, `--cache DIR`, `--workspace DIR`, `--offline`,
`--auth-file FILE` and `-v`. The default platform is the host's Linux platform
(`linux/arm64` on Apple silicon). `lock update` pins both `linux/arm64` and `linux/amd64`
unless `--platform` is given. Without `--lock`, the commands use `./mockyard.lock.yaml`, or
the packaged default lock (`src/mockyard/fetch/data/default.lock.yaml`) when that file does
not exist. Exit code 0 means success, 1 means failure or problems found.

Python API: `Fetcher.download(url, sha256=..., dest=...)`, `RegistryClient.pull(ref,
platform)`, and `CurlOciImageSource(...).fetch(ref, platform=...)`. The last one returns an
`ImageArchive` with `ref`, `path`, `names`, `platform`, `digest`, `manifest_digest` and
`config_digest`. That is the shape the cluster layer's `ImageSource` Protocol expects.

## How a download works

1. **Cache check first.**
   - A pinned digest that is already in `blobs/` is served from the cache: no request.
   - An unpinned URL that was fetched before is served through `index.json` (url -> digest),
     unless `--refresh` is given.
2. **Offline mode** (`--offline` or `MOCKYARD_OFFLINE=1`). A cache miss is an
   `OfflineMissError` that names the artifact. No request is made at all: an offline
   `Fetcher` also runs on a `NoNetworkCurl`, which raises on any request (and records it),
   so a code path that forgot the cache check cannot reach the network either.
3. **One curl process per request.**
   - The URL, the headers and any credentials go to curl on stdin (`-K -`), never on argv, so
     tokens do not show up in `ps` or in logged command lines.
   - `--no-location` keeps a `-L` in `~/.curlrc` from following redirects.
   - Other settings: `--connect-timeout 30`, and a stall timeout of 1 KiB/s for 60 s.
4. **Redirects are followed by hand.**
   - Credentials go only to the origin (scheme, host, port) of the URL they were given for.
   - Blob CDNs, `get.jenkins.io` mirrors and GitHub release-asset hosts never see a token.
5. **Retries and resume.**
   - Transient failures get up to 5 attempts with exponential backoff: connect and resolve
     errors, timeouts, cut connections, HTTP 408/429/5xx (`Retry-After` is honoured).
   - Each retry starts from the original URL, so a registry hands out a fresh presigned CDN
     URL. It then resumes the partial file with `Range: bytes=N-`.
   - If a resumed file fails its digest check, it is downloaded once more from byte 0.
6. **Verification.**
   - The partial file is hashed and renamed into `blobs/sha256/<hex>` only when it matches.
   - A mismatch is a `DigestMismatchError` that shows both digests. Nothing is stored.
7. **TLS failures** (curl exit 35/60/…).
   - A second, credential-free `curl -k -w %{certs}` probe reads the certificate chain the
     server presented.
   - The error then names the subject and issuer of each certificate and says what to do (see
     "Corporate network" below).

**Registry client.**
- It speaks the distribution API: `/v2/<repo>/manifests/<ref>` and `/v2/<repo>/blobs/<digest>`.
- Auth: anonymous Bearer tokens (a 401 with `WWW-Authenticate: Bearer realm=...`), Basic
  auth, and optional credentials from a docker-style auth file (`--auth-file`,
  `MOCKYARD_REGISTRY_AUTH_FILE` or `REGISTRY_AUTH_FILE`). Logins go to the token realm, or to
  the registry for Basic auth, and are never logged.
- Manifests and digests:
  - Manifest lists and OCI indexes are resolved to the requested platform. Attestation
    entries are skipped.
  - Every manifest is checked against the digest it was requested by and against
    `Docker-Content-Digest`.
  - Every blob is checked against its descriptor's digest and size.
- Layers download 4 at a time.
- Mirrors: `MOCKYARD_REGISTRY_MIRRORS="docker.io=artifactory.corp/docker-remote"` changes
  where requests go. Image names and digests stay the upstream ones.

## Cache layout

Default location: `<workspace>/.tools/cache`. Override it with `MOCKYARD_CACHE` or `--cache`.

```
blobs/sha256/<hex>      every verified artifact: manifests, indexes, configs, layers, binaries,
                        wheels, plugins, and the layers/configs/manifests derive.py writes
index.json              {"urls": {url: digest}, "refs": {image ref: digest},
                         "git": {git state key: bundle digest}}
archives/<key>.tar      image archives (derived; key = manifest digest + platform + names)
derived/                memo files: layer keys -> digests, base-image path metadata
git/<key>.git           bare repository per git source location (key: sha256 of the URL or
                        absolute path, 24 hex): the objects fetched from it, each fetched id
                        kept by a ref refs/keep/<id>; no gc
tmp/                    partial downloads (resumed), per-artifact lock files
```

`index.json` also has a `git` table: git state key -> digest of the bundle built for it
(the bundle itself is an ordinary blob under `blobs/`).

- Several `mockyard` processes can share one cache. Each artifact has its own file lock, and
  `index.json` is updated under a lock.
- `archives/` and `derived/` can be deleted at any time.
- The PoC cache (`pocs/fetch/out/cache`) has the same `blobs/` layout and can be hard-linked
  into it.

## Image archives

Archives are written on demand, only where something loads one: the Kind node image and the
registry proxy's image (loaded into the host runtime), `image pull --out`, and `image build
--load`. The nodes pull from the cache through the registry proxy and need none.

Each archive is a single-platform tar in the **combined** format:
- an OCI layout (`oci-layout`, `index.json`, `blobs/`) whose index points at the platform
  manifest,
- plus a docker-archive `manifest.json` over the same blobs.

Names:
- Every name is an `index.json` entry annotated `io.containerd.image.name`.
- An image pulled by digest also carries `name@<index digest>` and `name@<platform digest>`,
  so `ctr import` (Kind) registers them and digest-pinned pods start without a pull.
- `manifest.json` `RepoTags` hold the tag names only. Podman reads `index.json` when it has
  one entry and falls back to `manifest.json` when it has several.

## Lock file (`mockyard.lock.yaml`)

```yaml
version: 1
images:
- ref: docker.io/library/python:3.12-slim-bookworm
  digest: sha256:935c3c5b...03df          # the index (or single manifest) the tag resolved to
  platforms:                             # platform -> platform manifest digest
    linux/amd64: sha256:0f086103...
    linux/arm64: sha256:df540bfd...
files:
- name: kubectl
  url: https://dl.k8s.io/release/v1.31.14/bin/linux/arm64/kubectl
  sha256: 3abb0c2d...
  purpose: tool          # kind-binary | helm-chart | manifest | jenkins-plugin | python-wheel | os-package | tool | other
  platform: linux/arm64  # omitted when platform-independent
  version: v1.31.14
- name: deb:git          # a Debian package the emulator image unpacks (recipe pin)
  url: https://snapshot.debian.org/file/b7f900d9...077c9/git_2.39.5-0%2Bdeb12u3_arm64.deb
  sha256: 43517654...5620
  size: 7152820
  purpose: os-package
  platform: linux/arm64  # the package's architecture (arm64 / amd64)
  version: 1:2.39.5-0+deb12u3
- name: kind
  url: https://github.com/kubernetes-sigs/kind/releases/download/v0.31.0/kind-darwin-arm64
  sha256: 88bf554f...
  purpose: kind-binary
  host_platform: darwin-arm64   # host binaries: the machine running mockyard, not the nodes
derived:                        # written by `lock update -f`: what a rebuild must produce
- recipe: emulators
  name: localhost/mockyard/emulators:0.0.1-dd974c023588
  platform: linux/arm64
  manifest_digest: sha256:cd893cbd...
git:                            # written by `lock update -f`: GHES `source:` repositories
- repository: acme/templates    # owner/name in the emulator
  source: ../upstream/templates # as in ghes.yaml
  patterns:                     # the refs patterns it was resolved from
    branches: [main, release/.*]
    tags: ['v\d+\.\d+\.\d+']
    unpinned: [release/.*]
  branches:                     # branch -> commit
    main: 3f1c0b1e...
    release/1.x: 9ad2e471...
  tags:
    v1.0.0: {object: 77b0c4a2..., commit: 9ad2e471...}   # annotated: tag object + commit
    v1.1.0: {object: 3f1c0b1e...}                        # lightweight: the commit
  unpinned: [release/1.x]       # follow the tip at fetch time; the id above is informational
```

An image entry may carry `only_platforms: [linux/amd64]`: it is needed on those node platforms
only (Istio 1.10's official images exist for amd64 only; the arm64 pilot image that replaces
them on arm64 nodes is needed there only). `lock update`, `fetch`, `bundle export` and the offline checks skip it
for other platforms. Kind binaries of different versions (a mixed modern/legacy topology) are
distinct entries: their version is part of the entry's key.

- **`lock update`** pins what is not pinned yet:
  - image tags become digests, and the platform manifests are filled in;
  - files without a sha256 are downloaded and hashed;
  - it adds the image recipes' inputs: the base images, the Debian packages of the emulator
    image, kubectl and kustomize, the Jenkins plugins, and the wheels selected from `uv.lock`
    for each platform. Wheel and `os-package` entries are replaced so they follow `uv.lock`
    and the recipe exactly.
  - the Jenkins plugin closure is re-resolved only when the requested plugins changed (the
    packaged list without `-f`; Mockyard's default set plus the topology's `jenkins.plugins`
    with `-f`) or with `--refresh`; otherwise no catalog is read and nothing is downloaded. A
    topology without Jenkins, or without plugin additions, never touches the catalog
    (docs/jenkins.md, "Plugins").
  - `--refresh` re-resolves every tag (and the Jenkins plugins against the current catalog).
- **`fetch --lock`** puts everything into the cache. It checks that each pinned index still
  points at the pinned platform manifest.
- **`lock verify`** checks that every artifact is present and re-hashes it (`--quick` checks
  presence only); for a git source, that the cache holds its bundle and that the bundle's
  pinned refs are the locked ids and it has no other refs.

The packaged default lock pins the images from the PoC, the 87 Jenkins plugins resolved for
2.479.1 (docs/jenkins.md), and kubectl/kustomize and the git `.deb` for both platforms. Its
`jenkins:` section records how the plugins were resolved:

```yaml
jenkins:
  core: 2.479.1
  requested: {ansicolor: null, configuration-as-code: null, ...}   # top-level -> pin or null
  added: [generic-webhook-trigger, matrix-auth]                     # a project's additions
  catalog: c1228f...           # sha256 of the plugin-versions.json that resolved it (informational)
  requires: {git: [git-client, scm-api, ...], ...}                 # the closure's edges
```

A lock written before this section listed the catalog as a file `jenkins-plugin-versions`;
`fetch`, `lock verify` and bundles ignore that entry (upstream replaces the document every few
hours, so its sha256 cannot be downloaded again), and the next `lock update` drops it.

## Git sources

The GHES emulator's `source:` repositories (docs/ghes.md) are the one input that is not
downloaded with curl: the host's own `git` resolves and fetches them, with the user's git
configuration (credential helpers, `insteadOf`, SSH keys and `core.sshCommand` work as in the
user's shell). Mockyard adds only: `GIT_TERMINAL_PROMPT=0`, `GIT_SSH_COMMAND="ssh -o
BatchMode=yes"` when no SSH command is configured, `GIT_LFS_SKIP_SMUDGE=1`,
`core.hooksPath=/dev/null`, no submodule recursion and no automatic gc/maintenance. It passes
no credentials and stores none.

- **Resolve** (`lock update -f`): `git ls-remote --heads --tags <source>` (a local path
  works the same way), filtered by the patterns, gives the lock entry. Git entries are always
  re-resolved by `lock update`, also without `--refresh`: the lock follows the source's refs
  as they are when you run it, and the report lists what changed
  (`git acme/templates: refs/heads/main <old> -> <new>`, `+ refs/tags/v1.2.0`).
- **State key**: sha256 over the repository name, the source, the pinned refs with their ids
  and the names of the unpinned branches (not their ids). It names the bundle in the cache.
- **Fetch** (`ensure_bundle`):
  1. If the cache index has a bundle for the state key and it is in `blobs/`, that is the
     result: no git process touches the source. `mockyard fetch -f` refreshes entries with
     unpinned branches (their tips are looked up again); `up`, `wire`, `config push` and
     `config export` do not.
  2. Otherwise the wanted refs are the pinned ones at their locked ids plus, for unpinned
     branches, the source's current tip (`ls-remote`; a branch that disappeared upstream keeps
     its locked id, reported).
  3. Objects already in the source's bare repository under `git/` are not fetched again.
     Missing ones are fetched **by name** where the source's ref still has the locked id
     (`git fetch --no-tags <source> +refs/heads/main:refs/incoming/heads/main ...`, full
     history), and **by id** otherwise (`git fetch <source> <id>`, which works when the server
     still serves the object: GitHub and git's protocol v2 serve reachable commits).
  4. A locked object still missing is an error, naming the repository, each ref, its locked id
     and what the source has now (`refs/heads/main is locked at <a>, the source has <b>`), with
     the hint to run `mockyard lock update`. Nothing is substituted.
  5. The bundle is built in a scratch repository that borrows the objects (alternates) and
     has exactly the wanted refs: `git bundle create <out> --branches --tags`. It goes into
     `blobs/` like any artifact and the index maps the state key to it. Later runs reuse the
     same file (byte for byte), so the emulator sees no change until the lock changes.
- **Offline**: a state the cache does not hold is an error naming the repository
  (`offline: git acme/templates (source ...) is not in the cache`); for unpinned branches the
  last fetched state is used.
- **Reachability** (`doctor`): the hosts of remote sources (`git.example.com` for
  `git@git.example.com:acme/t.git` or `https://git.example.com/...`) are listed with the role
  `git source`; they are not probed (check with `git ls-remote <source>`, which also checks
  your credentials). Local paths and `file://` URLs have no host.

## Offline bundle

```
mockyard-bundle.json   first member: format, version, platforms, host_platforms,
                       blobs [{digest, size}], urls {url: digest}, refs {image ref: digest},
                       git {git state key: bundle digest}
lock.yaml              the lock the bundle was made from
blobs/sha256/<hex>     one per blob, sorted; uncompressed tar (layers are already gzip)
```

**Export** writes the blobs the lock names for the given node platforms and host platforms
(Kind CLI; default with `-f`: this machine). It fails if the cache lacks any of them (run
`fetch --lock` first; `bundle export -f` fetches them itself). Derived images are not in the
bundle: they are rebuilt from their inputs, which are.

**Import is strict.** It rejects:
- absolute paths, `..`, backslashes and unexpected member names;
- links, devices and directories;
- duplicate members;
- a manifest that is not the first member.

Every blob is hashed while it is extracted and compared with its name and size. It is renamed
into the cache only after it verified. After an import:
- `fetch --lock`, `image pull` (by tag too, thanks to `refs`), `lock verify` and both image
  recipes work with `--offline`;
- the git sources' bundles are found through the `git` table (an offline `up` seeds the
  GHES emulator from them without the source);
- a recipe build from a bundle gives the same digest as an online build.

Typical use, for a topology (docs/offline.md):

```
online$  mockyard lock update -f mockyard.yaml
online$  mockyard bundle export -f mockyard.yaml -o env.bundle.tar
offline$ mockyard up -f mockyard.yaml --bundle env.bundle.tar
```

Or for a hand-written lock:

```
online$  mockyard lock update --lock env.lock.yaml
online$  mockyard fetch --lock env.lock.yaml --platform linux/arm64
online$  mockyard bundle export --lock env.lock.yaml --platform linux/arm64 --out env.bundle.tar
offline$ mockyard bundle import env.bundle.tar --lock-out env.lock.yaml
offline$ MOCKYARD_OFFLINE=1 mockyard image build emulators
```

## Derived images (`derive.py`) and recipes (`recipes.py`)

**`derive()` appends layers to a cached base image. The output is reproducible:**
- Tar entries are sorted, with mtime 0, explicit modes, numeric uid/gid and no user names.
- Gzip uses mtime 0 and no file name.
- Parent directories keep the metadata they have in the base. A path that would write through
  a symlink in the base is refused.
- The config gets new diff_ids, history, Env, Entrypoint/Cmd, WorkingDir, Labels and User.
- The manifest gets new layer descriptors of the base's media type (OCI or Docker v2).
- The same inputs give the same manifest digest, also in a fresh cache.

**`emulators`** produces `localhost/mockyard/emulators:<version>-<12 hex of the inputs>`, for
linux/arm64 and linux/amd64.
- Base: `python:3.12-slim-bookworm` (pinned; Debian 12, glibc 2.36). It has `sh`, coreutils
  and the libraries git links against (`libpcre2-8`, `zlib`, `libc`), but no git.
- Layer 1: **git 2.39.5** (`1:2.39.5-0+deb12u3`), the server-side part of Debian's `git`
  package, unpacked by `debs.py` in pure Python (no dpkg, maintainer scripts never run):
  - `/usr/bin/git`, `/usr/lib/git-core/git` (a link to it: Debian ships two identical copies),
    `git-http-backend`, the `git-upload-pack` / `git-receive-pack` links, the `git init`
    templates (no sample hooks) and the copyright file. About 6 MB unpacked, 2.8 MiB
    compressed.
  - Left out: `git-remote-http(s)` and everything else that needs libcurl (the emulator never
    acts as an HTTP client: it only runs `http-backend`, `upload-pack`, `receive-pack` and
    plumbing such as `merge-tree --write-tree`, which needs git >= 2.38), the perl and shell
    porcelain, `git-daemon`, `git-shell`, `scalar`, docs and translations.
  - Pinned per architecture by sha256, from snapshot.debian.org's content-addressed
    `/file/<sha1>/<name>` URLs: snapshot keeps every file Debian ever published, and these
    paths never move (`deb.debian.org/debian/pool/...` drops a file once a newer version
    replaces it). The fetcher follows nothing: the URL serves the file directly.
  - The build checks, in pure Python, that every `DT_NEEDED` library and the ELF interpreter
    of each shipped binary, and the `sh`, `cat`, `mv` that the GHES `post-receive` hook runs,
    are in the base image (or the layer), and that the binaries match the target
    architecture. A re-pinned base that lost a library fails the build with the soname.
  - `.deb` input is treated as hostile: strict `ar` parsing (magic, sizes, names,
    duplicates, truncation), and data members that are absolute, contain `..` or `\`, are
    devices or FIFOs, hard links to anything but an earlier regular file, or symlinks whose
    relative target climbs above the root are refused; setuid/setgid bits are dropped. The
    selection must match every pattern (a moved file fails the build). Extracted files are
    memoised under `derived/debs/`, so a warm build does not decompress the package again.
  - `xz` and `gzip` data tars are read with the standard library; `zstd` needs Python 3.14
    (`compression.zstd`), otherwise it is a clear error (Debian 12 uses xz).
- Layer 2: **debugging tools** for `kubectl exec` into the emulator Pod, from pinned `.deb`
  files the same way (binaries, libraries and copyright files only; no man pages, `/etc`
  defaults or init scripts): `curl` 7.88.1 with the libraries `libcurl4` needs that the slim
  base lacks (`libcurl4`, `libbrotli1`, `libnghttp2-14`, `libpsl5`, `librtmp1`, `libssh2-1`,
  `libldap-2.5-0`, `libsasl2-2`, `libsasl2-modules-db`), `less` 590 and `procps` 4.0.2 (`ps`,
  `top`, `free`, `pgrep`/`pkill`, `kill`, `watch`, `uptime`, `vmstat`, ... with
  `libproc2-0`). 1.7 MiB compressed, about 5 MB unpacked. Packages that ship `/bin/...` or
  `/lib/...` are moved to `/usr/...` because the base is merged-/usr. Not registered in
  dpkg's database (no dpkg run): `dpkg -l` does not list them.
- Layer 3: `kubectl` v1.31.14 and `kustomize` v5.8.3 in `/usr/local/bin`. The sha256 per
  platform is pinned in the recipe.
- Layer 4: the runtime closure of `mockyard` from `uv.lock`.
  - Markers are evaluated for CPython 3.12 on Linux. Extras are followed.
  - For each package the most specific compatible wheel is picked: `cp312` ABI first, then
    abi3, then pure Python. The platform must be manylinux up to glibc 2.36; musllinux and
    macOS wheels are never picked.
  - The wheels are unpacked into `/opt/mockyard/site`, which is on `PYTHONPATH`.
  - A package with no compatible wheel is an error that lists the wheels it has. The recipe
    never builds from source.
- Layer 5: the `mockyard` and `mockyard_emulators` packages from the source tree (no
  `__pycache__`), plus a minimal `.dist-info`.
- The tag hash covers the base digest, the Debian package pins and selection, the packages and
  their wheel hashes, the tool pins, both source trees and the recipe version (2 since the slim
  base). The hash is the same for every platform.
- Size: 70.9 MiB compressed / 249 MB unpacked on arm64, 73.4 MiB / 226 MB on amd64 (was
  377 / 1125 with `python:3.12-bookworm`); docs/performance.md.
- Why glibc/Debian slim and not Alpine (measured 2026-11-13): `python:3.12-alpine` is
  17.7 MiB compressed against 42.9 MiB for slim-bookworm, and Alpine's git needs
  `git` + `git-daemon` (http-backend) + `pcre2` + the libcurl tree (about 4.5 MiB), so the
  image would shrink by roughly another 25 MiB (71 -> about 45 MiB). Against that: musl's
  resolver handles Kubernetes' `search`/`ndots:5` differently from glibc (the emulators
  resolve cluster and alias names), the Python wheels would switch to musllinux builds, and
  above all Alpine's mirrors keep only the current build of each package
  (`v3.22/main/aarch64/git-2.49.0-r0.apk` already answers 404 after the 2.49.1 update) with no
  snapshot archive, so a pinned `.apk` would not stay fetchable. Debian's snapshot archive
  keeps every `.deb` for good.
- Inside the Pod: `bash`, coreutils, `grep`/`sed`, `perl-base`, Python, git, kubectl, curl,
  less and procps. Not any more (they were in the full bookworm base): compilers, headers,
  `wget`, the ssh client, mercurial and subversion. For more, use
  `kubectl debug -it <pod> --image=<toolbox> --target=<container>`.

**`jenkins`** produces `localhost/mockyard/jenkins:2.479.1-<hash>`.
- Base: stock `jenkins/jenkins:2.479.1-lts-jdk17` (pinned in `data/jenkins-plugins.yaml`).
- One layer adds the effective closure's `jenkins-plugin` files as
  `/usr/share/jenkins/ref/plugins/<name>.jpi`, owned 1000:0, mode 0644. The plugins download
  6 at a time. The tag's hash covers every plugin's name, version and sha256, so a project
  that adds plugins gets its own image.
- The recipe takes the plugin list as is: the packaged lock's for a topology without
  additions, the topology's lock's otherwise (refused when that lock was resolved for another
  request: `mockyard lock update -f`). `mockyard lock update` writes it, resolving the
  dependency closure of the requested top-level plugins from `plugin-versions.json` (versions,
  URLs and sha256; `get.jenkins.io` has no `.sha256` files), with the default closure fixed
  for a project's additions. `mockyard lock jenkins-plugins [-f TOPOLOGY]` prints the tree
  from the lock alone (no network). Details: docs/jenkins.md.

`--load podman|docker` runs `<engine> load -i <archive>`. The archive itself stays in
`archives/` (it also loads with `ctr images import` or `kind load image-archive`).

## Corporate network (TLS-intercepting proxy)

1. **Check the machine:** `mockyard doctor -f mockyard.yaml` (the machine checks plus these,
   for what the topology needs; the CA is exported automatically when interception is
   detected) or `mockyard fetch --doctor --lock env.lock.yaml`. It reports:
   - **curl**: the version, the TLS backend in use, and where curl gets its trust from.
     - On macOS, `/usr/bin/curl` (LibreSSL) uses `/etc/ssl/cert.pem` and falls back to the
       keychain trust settings, so a CA in the System keychain is trusted.
     - On Linux it uses the distro bundle.
     - Proxy variables are shown with their credentials masked.
   - **TLS interception**:
     - Doctor fetches `registry-1.docker.io`'s chain with curl and verifies it with Python's
       TLS stack against the public CA set only (Mozilla's, from `certifi`). This needs no
       vendor list.
     - If curl accepts the chain but the public set does not, the path is intercepted. The
       issuer is reported.
   - **reachability**: every host the lock needs, probed with small requests. That covers
     registries, token realms, the CDN hosts that blobs redirect to, file hosts and their
     redirect targets. **That list is the allowlist to request.** On this network it was:
     `registry-1.docker.io`, `auth.docker.io`, `production.cloudfront.docker.com`, `quay.io`,
     `cdn01.quay.io`, `ghcr.io`, `pkg-containers.githubusercontent.com`, `dl.k8s.io`,
     `github.com`, `release-assets.githubusercontent.com`, `updates.jenkins.io`,
     `get.jenkins.io`, plus one Jenkins mirror (it varies: here `mirror.twds.com.tw`).
     `files.pythonhosted.org` is added once the lock lists wheels.
2. **Make the CA trusted by the system curl** if interception is detected:
   - macOS: import the corporate root into the System keychain and set it to "Always Trust".
   - Linux: copy it to `/usr/local/share/ca-certificates/` and run `update-ca-certificates`
     (Debian/Ubuntu), or use `update-ca-trust` (Fedora/RHEL).
   - Fallback: set `CURL_CA_BUNDLE=/path/bundle.pem`. On macOS, if the LibreSSL path does not
     pick up the CA, try `CURL_SSL_BACKEND=secure-transport`.
3. **Export the CA for other tools:** `mockyard fetch --doctor --export-ca corp-ca.pem`.
   - It writes the certificates in the OS trust store that are CAs (basicConstraints
     `CA:TRUE`) and are not public roots. Sources: the macOS System and login keychains via
     `security find-certificate -a -p`, or the Linux system bundle.
   - It then checks that the exported bundle makes the probe host verify.
4. **Proxy:** curl honours `https_proxy`/`HTTPS_PROXY`, `http_proxy`, `ALL_PROXY`, `NO_PROXY`
   and `~/.curlrc` (where proxy credentials can live). The User-Agent stays curl's own unless
   `MOCKYARD_USER_AGENT` is set.
5. **Run** `mockyard fetch --lock env.lock.yaml`. A TLS failure prints the presented chain and
   these steps.

## Limits

- **Not verified through the real middlebox.** The interception check and the CA export ran
  only on the development machine (no interception, no private CA). The keychain fallback of Apple's curl
  is the PoC's inference.
- **Reproducibility** holds on one machine and Python build. Gzip output depends on the zlib
  version, so another machine may produce different layer digests for the same inputs. The
  pinned inputs are still identical.
- **Git sources**: no shallow or depth-limited history, no commits that no named ref reaches,
  no LFS content, no submodules; without `-f`, `fetch --lock` skips git entries (their
  relative paths and patterns come from the topology's `ghes.yaml`). Cache garbage collection
  does not exist for `git/` either.
- **Not supported:**
  - zstd layers (pulling works, deriving from them does not), and schema-1 manifests;
  - foreign or non-distributable layers;
  - credential helpers (`credsStore`), only `auths` entries in the auth file;
  - cache garbage collection.
- **Wheels:**
  - The selection assumes glibc 2.36 (bookworm) and CPython 3.12. It reads the exact Python
    version from the base image's `PYTHON_VERSION` for marker evaluation.
  - Wheel `.data/headers` and `.data/data` are not installed.
  - No bytecode is precompiled: `PYTHONDONTWRITEBYTECODE=1` is set.
- **amd64 under emulation:** the amd64 emulator image was built; its Python imports, git,
  `git-http-backend`, kustomize and the full git traffic test
  (`tests/fetch/test_emulator_image.py` with `MOCKYARD_TEST_PLATFORM=linux/amd64
  MOCKYARD_TEST_EMULATED_GIT=1`) ran under Podman's emulation. `kubectl` (Go) crashes under that user-mode
  emulation (`lfstack.push`), which is a known emulator limitation and not an image defect.
  It was not run on a real amd64 host.
- **Kind:** the registry proxy serves the images to the nodes straight from `blobs/sha256/`
  (mounted read-only into its container): only the images an environment declares, and only
  blobs those images reference (see "Image archives" for where archives are still written).
