# Golden capture: real Spinnaker 1.25.4

Records what a real Spinnaker 1.25.4 does so the Mockyard Spinnaker emulator can be checked
against it. Output: `fixtures/spinnaker/1.25.4/` (index in its `README.md`); write-up:
`docs/poc-findings/golden.md`.

## Prerequisites

- A worktree of the old harness (a private repository), its path in `GOLDEN_WORKTREE`. It carries the
  stack changes for the capture: profile `profiles/golden.yaml` (cluster `golden-capture`, Rosco
  off, Echo on), manifest `manifests/spinnaker-golden.yaml`, image-archive loading
  (`CICD_IMAGE_ARCHIVES`), and a `kind get clusters` workaround for current Podman.
- Image archives (the 1.25.4 tags are no longer on `us-docker.pkg.dev`; MinIO's tag no longer
  pulls from Docker Hub). `stack.py` verifies each archive's SHA-256 before loading it:
  - `GOLDEN_BUNDLE`: a folder with the archives of gate, orca, clouddriver, front50 and minio
    (the Spinnaker ones are published as release assets of
    https://github.com/aluminous/cloud-backports);
  - `GOLDEN_ECHO_ARCHIVE` (default `pocs/golden/out/images/echo-2.15.0-20201009170017.tar`), made with
    `podman pull --platform linux/amd64 gcr.io/spinnaker-marketplace/echo:2.15.0-20201009170017 &&
    podman save -o <path> <that image>`.
- About 7 GiB free in the Podman VM disk and memory; `stack.py up` frees the duplicate layer blobs
  after loading.

## Run

```bash
pocs/golden/run.sh                       # everything, then tears down (KEEP=1 to keep the cluster)

# or step by step
uv run python pocs/golden/stack.py up    # ~10 min
uv run python pocs/golden/a_gate_api.py  # needs a fresh stack (records the empty initial state)
uv run python pocs/golden/b_reference.py
uv run python pocs/golden/c_variants.py [sequential configmap namespace skipexpr skipexpr-safe rerun]
uv run python pocs/golden/d_failures.py [case ...]
uv run python pocs/golden/f_expressions.py
uv run python pocs/golden/e_echo.py      # after B and D (summarises their Echo events)
uv run python pocs/golden/h_github_artifact.py
uv run python pocs/golden/g_versions.py
# session 2 (needs Rosco: profile golden has rosco_enabled: true)
uv run python pocs/golden/j_preconditions.py [case ...]
uv run python pocs/golden/k_wait_judgment.py [case ...]
uv run python pocs/golden/m_manifests.py [case ...]
uv run python pocs/golden/p_bake.py [case ...]
uv run python pocs/golden/q_child_pipeline.py [case ...]
uv run python pocs/golden/r_composite.py [case ...]
uv run python pocs/golden/s_expressions2.py            # one extra run + builds expressions-stages/corpus.json
GOLDEN_VERSIONS_DIR=stages/versions uv run python pocs/golden/g_versions.py
uv run python pocs/golden/slim.py --only stages/ expressions-stages/   # never rewrites session-1 files
# session 3 (fixtures/spinnaker/1.25.4/features/; the capture worktree's manifest also lists
# `job` in both accounts' kinds; ROLLOUTS_ARCHIVE = the Argo Rollouts v1.8.3 arm64 archive)
uv run python pocs/golden/z_auth.py                    # first: creates refapp
uv run python pocs/golden/y_rollouts.py install        # Argo Rollouts controller into the cluster
uv run python pocs/golden/t_concurrency.py [case ...]  # these six can run in parallel
uv run python pocs/golden/u_triggers.py
uv run python pocs/golden/v_artifacts.py [case ...]
uv run python pocs/golden/w_run_job.py [case ...]
uv run python pocs/golden/x_timeouts.py [case ...]
uv run python pocs/golden/y_rollouts.py [case ...]
uv run python pocs/golden/slim.py --only features/
# session 4 (features/artifact-expressions/; deploys nothing; run4-docker.sh does it without the
# old harness, see "Capture without Kubernetes"; run4.sh with it)
uv run python pocs/golden/za_artifact_expressions.py [case ...]
uv run python pocs/golden/slim.py --only features/artifact-expressions/
uv run python pocs/golden/index.py       # regenerates fixtures/spinnaker/1.25.4/README.md
uv run python pocs/golden/stack.py reset # wipe Front50/Redis state without recreating the cluster
uv run python pocs/golden/stack.py down
```

## Capture without Kubernetes

For cases that deploy nothing, `docker_stack.py` runs the real services in plain containers. It
needs neither the old harness nor an image bundle, only an amd64 container runtime, `uv`, `curl`,
about 7 GiB of memory and 7 GiB of disk, and access to ghcr.io and Docker Hub (images are pulled by
digest or tag on first use). Session 4 was recorded this way; the stack is up in about 2 minutes.

```bash
pocs/golden/run4-docker.sh               # up, record, check, slim, index, down (KEEP=1 leaves it up)

# or another scenario script, step by step
uv run python pocs/golden/docker_stack.py up      # removes everything again if it fails
export GOLDEN_GATE_URL=http://127.0.0.1:28084 GOLDEN_SINK_URL=http://127.0.0.1:28090
uv run python pocs/golden/za_artifact_expressions.py [case ...]
uv run python pocs/golden/docker_stack.py check   # fails after an OOM kill or restart: discard and repeat
uv run python pocs/golden/docker_stack.py down    # keeps the service logs in out/logs/
```

- With both URLs set, `lib.py` talks to them directly; otherwise it port-forwards with kubectl.
  `GOLDEN_GITEA_URL` is optional. Scripts that call `kubectl` or Gitea need the full stack.
- Start from a fresh stack (`down`, `up`), so that no earlier execution is in the lists.
- The configuration is the recorded one, `fixtures/spinnaker/1.25.4/versions/spinnaker-config.yaml`,
  unchanged. Clouddriver's accounts `target-a` and `target-b` have no cluster behind them, but must
  stay: their names are in every execution's `authentication.allowedAccounts`. Gate fills that list
  once a minute, so `up` waits for it.
- Images: `ghcr.io/aluminous/cloud-backports/spinnaker-*`, the unmodified originals, pinned to the
  digests of `published.yaml` in that repository's release `spinnaker-1.25.4`. Their config digests
  are the `imageID`s in `versions/pods-image-ids.json`.
- Storage is RustFS instead of MinIO (whose official images and binaries are withdrawn). The script
  creates the bucket, because RustFS refuses the location constraint Front50 sends.
- To validate a changed stack, record an existing case into another folder
  (`GOLDEN_FIXTURES=/tmp/check`) and compare it with the committed one, ignoring ids, times, the
  sink's client address, the order in which Echo's concurrent deliveries arrive, and which moments
  the 1 s polls happened to hit. The committed files are slimmed: apply `slim.slim_polling` and
  `slim.compact_echo` to the new ones first.
- Echo refreshes its pipeline cache every 30 s. A v2 trigger sent before that is answered 202 and
  dropped, so wait after saving a pipeline (`ECHO_CACHE_WAIT`).
- "!! trigger" lines are refused triggers, which can be the expected result. "!! case" and
  "!! timed out" lines are problems.
- The raw files go to `pocs/golden/out/raw/`, which is not in git: archive that folder before the
  machine goes away.

## Pieces

- `sink/sink.py`: in-cluster recording HTTP server (webhook target and Echo REST receiver);
  journal on disk, NDJSON retrieval, per-prefix fault rules. Manifest: `k8s/sink.yaml`.
- `ghproxy.py`: host-side recording proxy in front of the GHES emulator (scenario H).
- `lib.py`: Gate exchange recorder, poller, sink and Gitea clients. `common.py`: shared setup.
- `docker_stack.py`, `run4-docker.sh`: the stack in plain containers (above).
- `inputs/`: the v2 template and the manifests pushed to Gitea.
- Session 2: `cases.py` (one recorded execution per case folder, stage builders);
  `k8s/sink.yaml` also deploys `rosco-proxy` and `clouddriver-proxy` (the sink with `UPSTREAM`
  set: forwards and journals every exchange); the worktree routes Orca's Rosco calls and Rosco's
  Clouddriver calls through them.
