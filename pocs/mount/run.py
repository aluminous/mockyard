#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PoC: host folder <-> Kind node (extraMounts) <-> pod (hostPath) under Podman on macOS.

Answers M0 PoC item 2 (Podman lane only) from docs/plan.md. Throwaway code, stdlib only.
Run:  uv run pocs/mount/run.py [--keep]
Creates cluster myd-poc-mount on network myd-poc-mount-net; both deleted on exit unless --keep.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import select
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OUT = HERE / "out"
SHARE = OUT / "share"  # host side of the mount
KIND = REPO / ".tools/bin/kind-v0.31.0"
NODE_IMAGE = (
    "kindest/node:v1.31.14@sha256:6f86cf509dbb42767b6e79debc3f2c32e4ee01386f0489b3b2be24b0a55aac2b"
)
CLUSTER = "myd-poc-mount"
NODE = f"{CLUSTER}-control-plane"
NET = "myd-poc-mount-net"
NODE_PATH = "/mockyard/share"
PY_IMAGE = "docker.io/library/python:3.12-alpine"
KUBECONFIG = OUT / f"kubeconfig-{CLUSTER}"
N_LAT = 20  # files per latency run
N_BULK = 1000
HOST_UID, HOST_GID = os.getuid(), os.getgid()

RESULTS: list[dict] = []
M: dict = {}
KEEP = False
CREATED = False


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(name: str, ok: bool, detail: str = "", assert_: bool = True) -> bool:
    tag = ("PASS" if ok else "FAIL") if assert_ else ("INFO-OK" if ok else "INFO-NO")
    RESULTS.append({"check": name, "ok": ok, "asserted": assert_, "detail": detail})
    print(f"{tag}: {name}" + (f" -- {detail}" if detail else ""), flush=True)
    return ok


def env() -> dict:
    e = dict(os.environ)
    e["KIND_EXPERIMENTAL_PROVIDER"] = "podman"
    e["KIND_EXPERIMENTAL_PODMAN_NETWORK"] = NET
    return e


def run(cmd, check_=True, input_=None, timeout=600):
    p = subprocess.run(cmd, env=env(), input=input_, capture_output=True, text=True, timeout=timeout)
    if check_ and p.returncode != 0:
        raise RuntimeError(f"failed ({p.returncode}): {' '.join(map(str, cmd))}\n{p.stdout}\n{p.stderr}")
    return p.stdout


def kc(*args, input_=None, check_=True, timeout=300) -> str:
    return run(["kubectl", "--kubeconfig", str(KUBECONFIG), *args], check_=check_, input_=input_, timeout=timeout)


def apply(objs) -> None:
    kc("apply", "-f", "-", input_=json.dumps({"apiVersion": "v1", "kind": "List", "items": objs}))


def pexec(pod: str, *args, timeout=300) -> dict:
    out = kc("exec", pod, "--", "python3", "/agent/agent.py", *args, timeout=timeout)
    return json.loads(out.strip().splitlines()[-1])


def cleanup() -> None:
    if KEEP:
        log("--keep: leaving cluster and network")
        return
    if CREATED:
        log("teardown")
        run([str(KIND), "delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(KUBECONFIG)], check_=False)
    if subprocess.run(["podman", "network", "exists", NET]).returncode == 0:
        run(["podman", "network", "rm", NET], check_=False)


def clock_offset() -> dict:
    """VM(pod) clock minus host clock, estimated from the min-RTT sample of `podman exec date`."""
    samples = []
    for _ in range(12):
        t0 = time.time()
        v = float(run(["podman", "exec", NODE, "date", "+%s.%N"]).strip())
        t1 = time.time()
        samples.append((t1 - t0, v - (t0 + t1) / 2))
    samples.sort()
    return {"offset_s": samples[0][1], "rtt_s": samples[0][0], "spread_s": max(s[1] for s in samples[:4]) - min(s[1] for s in samples[:4])}


def stats_ms(vals: list[float]) -> dict:
    if not vals:
        return {}
    v = sorted(x * 1000 for x in vals)
    return {"n": len(v), "min": round(v[0], 1), "median": round(statistics.median(v), 1),
            "p95": round(v[int(0.95 * (len(v) - 1))], 1), "max": round(v[-1], 1)}


# ---------------------------------------------------------------- host watchers
class HostWatch:
    """Polls a directory at several intervals and listens with kqueue (the vnode-event layer FSEvents sits on)."""

    def __init__(self, d: Path):
        self.d = d
        self.seen: dict[str, dict[str, float]] = {"poll10": {}, "poll200": {}, "kqueue": {}}
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=self._poll, args=("poll10", 0.01), daemon=True),
                        threading.Thread(target=self._poll, args=("poll200", 0.2), daemon=True),
                        threading.Thread(target=self._kq, daemon=True)]

    def _scan(self, key):
        now = time.time()
        for name in os.listdir(self.d):
            if name.endswith(".yaml") and name not in self.seen[key]:
                self.seen[key][name] = now

    def _poll(self, key, iv):
        while not self.stop.is_set():
            self._scan(key)
            time.sleep(iv)

    def _kq(self):
        fd = os.open(self.d, getattr(os, "O_EVTONLY", os.O_RDONLY))
        kq = select.kqueue()
        ev = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                           fflags=select.KQ_NOTE_WRITE)
        kq.control([ev], 0)
        while not self.stop.is_set():
            if kq.control(None, 1, 0.1):
                self._scan("kqueue")
        kq.close()
        os.close(fd)

    def __enter__(self):
        for t in self.threads:
            t.start()
        return self

    def __exit__(self, *a):
        time.sleep(1.0)
        self.stop.set()
        for t in self.threads:
            t.join()


def host_atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- stages
def setup_cluster() -> None:
    global CREATED
    if SHARE.exists():
        shutil.rmtree(SHARE)
    for sub in ["p2h", "h2p", "config", "state", "bulk-p2h", "bulk-h2p", "misc"]:
        (SHARE / sub).mkdir(parents=True)
    (SHARE / "config/settings.yaml").write_text("mode: readonly-config\n")
    cfg = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
           "nodes": [{"role": "control-plane", "image": NODE_IMAGE,
                      "extraMounts": [{"hostPath": str(SHARE), "containerPath": NODE_PATH}]}]}
    (OUT / "kind-mount.json").write_text(json.dumps(cfg, indent=2))
    # `kind get clusters` can fail under Podman 5.8 (see multicluster finding); ask podman directly.
    existing = run(["podman", "ps", "-a", "--filter", "label=io.x-k8s.kind.role", "--format", "{{.Names}}"]).split()
    CREATED = True
    if NODE in existing:
        run([str(KIND), "delete", "cluster", "--name", CLUSTER], check_=False)
    t0 = time.time()
    run([str(KIND), "create", "cluster", "--name", CLUSTER, "--config", str(OUT / "kind-mount.json"),
         "--kubeconfig", str(KUBECONFIG), "--wait", "240s"], timeout=900)
    M["create_seconds"] = round(time.time() - t0, 1)
    M["versions"] = {
        "podman_server": run(["podman", "version", "--format", "{{.Server.Version}}"]).strip(),
        "podman_client": run(["podman", "version", "--format", "{{.Client.Version}}"]).strip(),
        "kind": run([str(KIND), "version"]).strip(), "node_image": NODE_IMAGE,
        "vm_mount": run(["podman", "machine", "ssh", "mount | grep ' on /Users '"]).strip(),
        "node_mount": run(["podman", "exec", NODE, "sh", "-c", f"grep {NODE_PATH} /proc/mounts"]).strip(),
    }
    log(f"cluster up in {M['create_seconds']}s; {M['versions']}")

    agent = (HERE / "agent.py").read_text()

    def pod(name, mounts, volumes, sc=None):
        spec = {"containers": [{"name": "a", "image": PY_IMAGE, "command": ["sleep", "100000"],
                                "volumeMounts": [{"name": "agent", "mountPath": "/agent"}] + mounts}],
                "volumes": [{"name": "agent", "configMap": {"name": "agent"}}] + volumes,
                "terminationGracePeriodSeconds": 1}
        if sc:
            spec["securityContext"] = sc
        return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": "default"}, "spec": spec}

    share_vol = [{"name": "share", "hostPath": {"path": NODE_PATH, "type": "Directory"}}]
    apply([
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "agent", "namespace": "default"}, "data": {"agent.py": agent}},
        pod("rootpod", [{"name": "share", "mountPath": "/share"}], share_vol),
        pod("uidpod", [{"name": "share", "mountPath": "/share"}], share_vol,
            {"runAsUser": HOST_UID, "runAsGroup": HOST_GID}),
        pod("subpath", [{"name": "share", "mountPath": "/config", "subPath": "config", "readOnly": True},
                        {"name": "share", "mountPath": "/state", "subPath": "state"}], share_vol),
    ])
    kc("wait", "--for=condition=Ready", "pod/rootpod", "pod/uidpod", "pod/subpath", "--timeout=300s", timeout=320)
    M["clock"] = clock_offset()
    log(f"clock offset VM-host: {M['clock']}")


def stage_pod_to_host() -> None:
    off = M["clock"]["offset_s"]
    with HostWatch(SHARE / "p2h") as w:
        written = pexec("rootpod", "write", "/share/p2h", str(N_LAT), "0.3", "p2h")
    lat = {}
    for key, seen in w.seen.items():
        lat[key] = stats_ms([seen[n] - (t - off) for n, t in written.items() if n in seen])
        lat[key]["seen"] = f"{len(seen)}/{len(written)}"
    M["pod_to_host_latency_ms"] = lat
    ok_content = all((SHARE / "p2h" / n).read_text().startswith("kind: Probe") for n in written)
    no_tmp = not [p for p in (SHARE / "p2h").iterdir() if p.name.endswith(".tmp")]
    check("4a pod atomic write (temp+rename) visible on host, content intact, no temp leftovers",
          len(w.seen["poll10"]) == N_LAT and ok_content and no_tmp, json.dumps(lat["poll10"]))
    check("4a host poll at 200 ms sees pod writes", len(w.seen["poll200"]) == N_LAT, json.dumps(lat["poll200"]))
    check("4b host kqueue (vnode events, FSEvents layer) fires for pod-side writes",
          len(w.seen["kqueue"]) == N_LAT, json.dumps(lat["kqueue"]), assert_=False)


def stage_host_to_pod() -> None:
    off = M["clock"]["offset_s"]
    for poll_ms in (10, 200):
        d = SHARE / "h2p" / f"poll{poll_ms}"
        d.mkdir()
        p = subprocess.Popen(["kubectl", "--kubeconfig", str(KUBECONFIG), "exec", "rootpod", "--", "python3",
                              "/agent/agent.py", "watch", f"/share/h2p/poll{poll_ms}", str(N_LAT), "60", str(poll_ms)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert p.stdout is not None
        line = p.stdout.readline()
        if "READY" not in line:
            raise RuntimeError(f"watcher did not start: {line} {p.stderr.read() if p.stderr else ''}")
        written = {}
        for i in range(N_LAT):
            name = f"h2p-{i:03d}.yaml"
            host_atomic_write(d / name, f"kind: Probe\nseq: {i}\nwrittenBy: host\n")
            written[name] = time.time()
            time.sleep(0.3)
        out, err = p.communicate(timeout=120)
        res = json.loads(out.strip().splitlines()[-1])
        poll = stats_ms([res["polled"][n] - off - t for n, t in written.items() if n in res["polled"]])
        poll["seen"] = f"{len(res['polled'])}/{N_LAT}"
        ino = stats_ms([res["inotify"][n] - off - t for n, t in written.items() if n in res["inotify"]])
        ino["seen"] = f"{len(res['inotify'])}/{N_LAT}"
        M[f"host_to_pod_poll{poll_ms}_ms"] = {"poll": poll, "inotify": ino, "inotify_control_fired": res["inotify_control_fired"],
                                             "inotify_error": res["inotify_error"]}
        check(f"4b host write visible in pod (pod polls every {poll_ms} ms)", len(res["polled"]) == N_LAT, json.dumps(poll))
        if poll_ms == 10:
            check("4b inotify inside the pod works for pod-side writes (control)", res["inotify_control_fired"], assert_=False)
            check("4b inotify inside the pod fires for host-side writes", len(res["inotify"]) == N_LAT,
                  json.dumps(ino), assert_=False)


def stage_round_trip() -> None:
    """Clock-free: host writes ping, pod (polling 2 ms) answers with pong, host polls 2 ms."""
    din, dout = SHARE / "rt/ping", SHARE / "rt/pong"
    din.mkdir(parents=True)
    dout.mkdir(parents=True)
    p = subprocess.Popen(["kubectl", "--kubeconfig", str(KUBECONFIG), "exec", "rootpod", "--", "python3",
                          "/agent/agent.py", "pong", "/share/rt/ping", "/share/rt/pong", str(N_LAT), "2"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert p.stdout is not None
    p.stdout.readline()
    rtts = []
    for i in range(N_LAT):
        t0 = time.time()
        host_atomic_write(din / f"ping-{i:03d}.yaml", f"seq: {i}\n")
        target = dout / f"pong-{i:03d}.yaml"
        while not target.exists() and time.time() - t0 < 10:
            time.sleep(0.002)
        rtts.append(time.time() - t0)
        time.sleep(0.1)
    p.communicate(timeout=60)
    M["round_trip_ms"] = stats_ms(rtts)
    check("4a/4b clock-free round trip host->pod->host (both sides polling 2 ms)", max(rtts) < 10, json.dumps(M["round_trip_ms"]))


def stage_ownership_symlinks() -> None:
    misc = SHARE / "misc"
    (misc / "host-written.txt").write_text("host line\n")
    (misc / "host-target.txt").write_text("inside target\n")
    os.symlink("host-target.txt", misc / "host-link-rel")
    os.symlink(str(REPO / "README.md"), misc / "host-link-abs-out")  # outside the mounted tree
    os.symlink(str(misc / "host-target.txt"), misc / "host-link-abs-in")  # absolute host path into the tree
    root_res = pexec("rootpod", "misc", "/share/misc")
    uid_res = pexec("uidpod", "misc", "/share/misc")
    M["misc_root_pod"], M["misc_uid_pod"] = root_res, uid_res
    host = {}
    for name in ["owned-by-uid-0.yaml", f"owned-by-uid-{HOST_UID}.yaml"]:
        p = misc / name
        st = p.stat()
        writable = True
        try:
            with open(p, "a") as f:
                f.write("host append\n")
            p.rename(p.with_suffix(".renamed"))
            p.with_suffix(".renamed").rename(p)
        except OSError as e:
            writable = repr(e)
        host[name] = {"uid": st.st_uid, "gid": st.st_gid, "mode": oct(st.st_mode & 0o7777), "host_can_modify": writable}
    for name in ["pod-link-rel", "pod-link-abs-out"]:
        lp = misc / name
        try:
            host[name] = {"target": os.readlink(lp), "resolves_on_host": lp.exists(),
                          "head": lp.read_text()[:40] if lp.exists() else None}
        except OSError as e:
            host[name] = repr(e)
    M["host_view"] = host
    root_file = host["owned-by-uid-0.yaml"]
    check("4c root-pod file is owned by the host user and modifiable on the host",
          root_file["uid"] == HOST_UID and root_file["host_can_modify"] is True, json.dumps(root_file), assert_=False)
    check("4c pod sees host-written file and can append to it (root pod)", root_res.get("pod_can_append_host_file") is True,
          json.dumps(root_res.get("pod_view_of_host_file")), assert_=False)
    check("4c pod running as host UID can write to the mount", uid_res.get("pod_view_of_pod_file") is not None,
          json.dumps({"pod_view": uid_res.get("pod_view_of_pod_file"), "host_view": host[f"owned-by-uid-{HOST_UID}.yaml"]}), assert_=False)
    check("4c relative symlink inside the tree works both ways",
          root_res.get("pod_reads_host-link-rel", {}).get("ok") is True and host["pod-link-rel"]["resolves_on_host"] is True,
          assert_=False)
    check("4c host symlink leaving the mounted tree resolves in the pod",
          root_res.get("pod_reads_host-link-abs-out", {}).get("ok") is True,
          json.dumps(root_res.get("pod_reads_host-link-abs-out")), assert_=False)
    check("4c host absolute symlink pointing back into the tree resolves in the pod",
          root_res.get("pod_reads_host-link-abs-in", {}).get("ok") is True,
          json.dumps(root_res.get("pod_reads_host-link-abs-in")), assert_=False)


def stage_bulk() -> None:
    off = M["clock"]["offset_s"]
    # pod -> host: 1000 atomic small-file writes
    d = SHARE / "bulk-p2h"
    first = done = None
    res: dict = {}

    def writer():
        res.update(pexec("rootpod", "bulkwrite", "/share/bulk-p2h", str(N_BULK), timeout=600))

    th = threading.Thread(target=writer)
    th.start()
    t_end = time.time() + 600
    while time.time() < t_end:
        c = len([x for x in os.listdir(d) if x.endswith(".yaml")])
        if c and first is None:
            first = time.time()
        if c >= N_BULK:
            done = time.time()
            break
        time.sleep(0.05)
    th.join()
    p2h = {"pod_write_seconds": round(res["seconds"], 2),
           "files_per_second_in_pod": round(N_BULK / res["seconds"], 1),
           "host_sees_all_after_pod_start_s": round(done - (res["start"] - off), 2) if done else None,
           "host_sees_all_after_pod_end_s": round(done - (res["end"] - off), 3) if done else None}
    M["bulk_pod_to_host"] = p2h
    check(f"4c {N_BULK} pod-written files all visible on host", done is not None, json.dumps(p2h))
    # host -> pod
    p = subprocess.Popen(["kubectl", "--kubeconfig", str(KUBECONFIG), "exec", "rootpod", "--", "python3",
                          "/agent/agent.py", "bulkcount", "/share/bulk-h2p", str(N_BULK), "300"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert p.stdout is not None
    p.stdout.readline()
    t0 = time.time()
    for i in range(N_BULK):
        host_atomic_write(SHARE / "bulk-h2p" / f"e-{i:05d}.yaml", f"kind: Entity\nid: {i}\nname: entity-{i}\n")
    t1 = time.time()
    out, _ = p.communicate(timeout=400)
    r = json.loads(out.strip().splitlines()[-1])
    h2p = {"host_write_seconds": round(t1 - t0, 3),
           "pod_sees_all_after_host_end_s": round(r["complete"] - off - t1, 3) if r.get("complete") else None,
           "pod_count": r["count"]}
    M["bulk_host_to_pod"] = h2p
    check(f"4c {N_BULK} host-written files all visible in pod", r.get("complete") is not None, json.dumps(h2p))


def stage_subpath() -> None:
    r = pexec("subpath", "subpath")
    M["subpath"] = r
    check("4d read-only subPath of the shared mount is readable", r["read_config"].startswith("mode:"), r["read_config"].strip())
    check("4d read-only subPath rejects writes", "Read-only file system" in r["write_config"], r["write_config"])
    check("4d read-write subPath of the same mount accepts writes, visible on host",
          r["write_state"] == "ok" and (SHARE / "state/from-subpath-pod.yaml").exists(), r["write_state"])


def main() -> int:
    global KEEP
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    KEEP = ap.parse_args().keep
    OUT.mkdir(parents=True, exist_ok=True)
    atexit.register(cleanup)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    rc = 0
    try:
        setup_cluster()
        stage_pod_to_host()
        stage_host_to_pod()
        stage_round_trip()
        stage_ownership_symlinks()
        stage_bulk()
        stage_subpath()
    except Exception as e:  # noqa: BLE001
        check("unexpected error", False, repr(e)[:1500])
        rc = 1
    finally:
        (OUT / "results.json").write_text(json.dumps({"checks": RESULTS, "measurements": M}, indent=2, default=str))
    failed = [r for r in RESULTS if r["asserted"] and not r["ok"]]
    print(f"\n{len(RESULTS)} checks, {len(failed)} asserted failures; details in {OUT / 'results.json'}")
    return 1 if (failed or rc) else 0


if __name__ == "__main__":
    sys.exit(main())
