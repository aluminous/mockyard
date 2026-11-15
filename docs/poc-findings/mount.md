# PoC finding: host folder mounted into a Kind node and a pod (Podman on macOS)

Covers M0 PoC item 2 for the Podman lane only. DinD is not covered. Scripts:
`pocs/mount/run.py` runs on the host and `pocs/mount/agent.py` runs inside the pod. Evidence is in
`pocs/mount/out/` (`run2.log`, `results.json`). That folder is scratch and is not committed.

Re-run: `uv run pocs/mount/run.py [--keep]`. It creates cluster `myd-poc-mount` on network
`myd-poc-mount-net` and deletes both on exit. A run takes about 45 s and prints one
`PASS`/`FAIL`/`INFO` line per check. The final run exited 0: 19 checks, no asserted failures.
Results were the same across the two runs.

## Setup and versions

- Versions: Podman server 5.8.2 (client 6.1.4) with an `applehv` rootful machine, Kind v0.31.0,
  `kindest/node:v1.31.14@sha256:6f86cf50…ac2b`, pod image `python:3.12-alpine`.
- Path chain: host `/Users/<user>/.../mockyard/pocs/mount/out/share` → VM `/Users/...` (virtiofs,
  `context=system_u:object_r:nfs_t:s0`) → Kind `extraMounts` to node path `/mockyard/share`
  (the node sees the same virtiofs mount) → pod `hostPath` (`type: Directory`) at `/share`.
  No `selinuxRelabel` and no `propagation` setting was needed. Kind nodes are privileged.
- Clock: VM minus host offset was measured with the minimum-RTT sample of `podman exec <node> date`
  (RTT about 100 ms). That estimate has about 20 ms of bias. The round-trip test below shows the
  bias: one-way numbers come out about +20 ms for pod→host and about −15 ms for host→pod, while
  the measured round trip is 6.5 ms. **Treat the one-way figures as ±20 ms. The round trip is the
  reliable number.**

## Results

| # | Check | Result |
|---|---|---|
| a | Pod writes YAML atomically (temp file in the same dir + `fsync` + `rename`); host sees it, content intact, no temp leftovers | PASS, 20/20 |
| a/b | Clock-free round trip: host writes `ping`, pod (2 ms poll) writes `pong`, host (2 ms poll) sees it | **median 6.5 ms, max 7.6 ms**: effectively immediate both ways |
| a | Pod→host, host polls every 200 ms | median 122 ms, p95 209 ms, max 227 ms (polling dominates) |
| b | Host→pod, pod polls every 200 ms | median 98 ms, p95 169 ms, max 179 ms |
| b | **inotify inside the pod for host-side writes** | **Does not fire (0/20).** The control (a pod-side write in the same directory) fires. virtiofs does not deliver host changes as inotify events in the guest. |
| b | Host kqueue (`EVFILT_VNODE`/`NOTE_WRITE` on the directory) for pod-side writes | Fires, 20/20, latency below the clock uncertainty. I used kqueue as a stdlib stand-in for FSEvents. FSEvents itself is untested, but it is fed by the same kernel vnode events, so it very likely works. |
| c | Ownership of a pod-written file as seen on the host | Root pod and UID-501 pod both produce files owned by **the host user (501:20), mode 0644**. The host can append to and rename them (delete not separately tested). |
| c | Ownership inside the pod | virtiofs presents every file as owned by the **accessing UID**. The root pod sees host files as `0:0`; the UID-501 pod sees the same files as `501:20`. Both can append to host-written files. Running the pod as the host UID is **not needed**, and it neither helps nor hurts. |
| c | Relative symlink inside the tree | Works both ways. |
| c | Absolute symlink created on the host pointing outside the tree (`/Users/.../README.md`) | **Does not resolve in the pod** (ENOENT). The path does not exist in the pod's mount namespace. |
| c | Absolute symlink created on the host pointing back into the tree via its host path | **Does not resolve in the pod.** Host paths are not pod paths. |
| c | Absolute symlink created in the pod (`/etc/os-release`) | Created; on the host it points at the host's own `/etc/os-release`, which does not exist on macOS. |
| c | 1,000 small files written atomically by the pod | 0.37–0.39 s in the pod (**about 2,600 files/s**). Host saw all 1,000 within 30–50 ms of the last write. |
| c | 1,000 small files written atomically by the host | 0.10–0.12 s. Pod saw all 1,000 by the time the host finished (within clock error). |
| d | One `hostPath` volume of the parent, mounted twice with `subPath: config` (`readOnly: true`) and `subPath: state` (read-write) | PASS. Read-only side readable; writes fail with `EROFS`; read-write side writes visible on the host. |

## Recommendation for the real implementation

- **The mount transport works on Podman/macOS and should be the default there.** Mount one parent
  folder per environment (for example `.mockyard/<env>/`) into the hub node with `extraMounts`.
  Expose `config/` read-only and `state/` read-write with `subPath` on a single `hostPath` volume.
- **One file per entity is affordable.** 2,600 atomic writes/s, with all of them visible on the
  host within tens of milliseconds, is far above what the projector needs at a 200 ms debounce.
  Keep temp file + `fsync` + `rename` in the same directory, with dot-prefixed temp names that
  readers ignore. No partial files were observed.
- **The pod side must poll for host-side changes.** inotify inside the pod never fires for files
  written on the host. Config reconcile in `control` should poll (mtime/size scan at 200 ms is
  enough; latency is dominated by the interval) or be triggered through the admin API. Do not
  rely on watchdog/inotify there. On the host side, FSEvents/kqueue-based watchers (pytest helpers,
  agents) work, and so does a plain 200 ms poll.
- Ownership needs no handling. Everything lands as the host user. Running the emulator as root
  or as any UID is fine on this lane. Re-check this under DinD and Linux CI, where bind mounts
  keep real UIDs and root-owned files are likely.
- Only relative symlinks inside the tree are safe. The projector should never write absolute
  symlinks, and readers should not expect host-created absolute links to work in the pod.
- The `doctor` sentinel-file probe planned in the State contract section is easy: write a file in
  the pod and poll for it on the host (or the reverse). Both directions take under 10 ms.

## Untested or uncertain

- DinD and Linux CI lanes (the reason the sync transport exists): not tested here.
- FSEvents itself (kqueue used as a proxy); `fswatch` and `watchdog` are not installed.
- Behaviour after `podman machine stop/start` (shared VM; not restarted).
- Large files and sustained throughput beyond 1,000 small files; concurrent writers on both sides
  of the same file.
- One-way latencies carry about ±20 ms clock uncertainty (see Setup).
