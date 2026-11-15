"""In-pod helper for the mount PoC (runs with python3 inside python:3.12-alpine).

Subcommands print one JSON line on stdout (the last line). Timestamps are time.time() of the
node VM clock; the host side corrects them with a measured clock offset.
"""

import ctypes
import json
import os
import select
import struct
import sys
import threading
import time

IN_MODIFY, IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE = 0x2, 0x8, 0x80, 0x100


def atomic_write(path: str, text: str) -> None:
    tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)


def inotify_thread(path: str, seen: dict, stop: threading.Event) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(0)
    if fd < 0:
        seen["_error"] = f"inotify_init1 errno {ctypes.get_errno()}"
        return
    wd = libc.inotify_add_watch(fd, path.encode(), IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE)
    if wd < 0:
        seen["_error"] = f"inotify_add_watch errno {ctypes.get_errno()}"
        return
    while not stop.is_set():
        r, _, _ = select.select([fd], [], [], 0.1)
        if not r:
            continue
        buf = os.read(fd, 65536)
        now = time.time()
        i = 0
        while i < len(buf):
            _wd, mask, _cookie, ln = struct.unpack_from("iIII", buf, i)
            name = buf[i + 16 : i + 16 + ln].rstrip(b"\0").decode()
            i += 16 + ln
            if name and not name.startswith(".") and name not in seen:
                seen[name] = now
    os.close(fd)


def cmd_write(d: str, n: int, interval: float, prefix: str) -> None:
    os.makedirs(d, exist_ok=True)
    out = {}
    for i in range(n):
        name = f"{prefix}-{i:03d}.yaml"
        atomic_write(os.path.join(d, name), f"kind: Probe\nseq: {i}\nwrittenBy: pod\n")
        out[name] = time.time()
        time.sleep(interval)
    print(json.dumps(out))


def cmd_watch(d: str, n: int, timeout: float, poll_ms: int) -> None:
    os.makedirs(d, exist_ok=True)
    ino: dict = {}
    stop = threading.Event()
    th = threading.Thread(target=inotify_thread, args=(d, ino, stop), daemon=True)
    th.start()
    time.sleep(0.3)
    # control: a pod-side write must fire inotify (proves the watcher works)
    ctrl = os.path.join(d, "control-pod-write.txt")
    atomic_write(ctrl, "x")
    time.sleep(0.3)
    control_fired = "control-pod-write.txt" in ino
    os.unlink(ctrl)
    print("READY", flush=True)
    polled: dict = {}
    end = time.time() + timeout
    while time.time() < end and len([k for k in polled if k.endswith(".yaml")]) < n:
        for name in os.listdir(d):
            if name.endswith(".yaml") and name not in polled:
                polled[name] = time.time()
        time.sleep(poll_ms / 1000)
    time.sleep(0.5)
    stop.set()
    ino.pop("control-pod-write.txt", None)
    print(json.dumps({"polled": polled, "inotify": {k: v for k, v in ino.items() if k.endswith(".yaml")},
                      "inotify_error": ino.get("_error"), "inotify_control_fired": control_fired}))


def cmd_bulkwrite(d: str, n: int) -> None:
    os.makedirs(d, exist_ok=True)
    t0 = time.time()
    for i in range(n):
        atomic_write(os.path.join(d, f"e-{i:05d}.yaml"), f"kind: Entity\nid: {i}\nname: entity-{i}\nstatus: open\n")
    t1 = time.time()
    print(json.dumps({"start": t0, "end": t1, "seconds": t1 - t0}))


def cmd_bulkcount(d: str, n: int, timeout: float) -> None:
    print("READY", flush=True)
    t0 = time.time()
    first = None
    while time.time() - t0 < timeout:
        try:
            c = len([x for x in os.listdir(d) if x.endswith(".yaml")])
        except FileNotFoundError:
            c = 0
        if c and first is None:
            first = time.time()
        if c >= n:
            print(json.dumps({"complete": time.time(), "first": first, "count": c}))
            return
        time.sleep(0.05)
    print(json.dumps({"complete": None, "count": c}))


def cmd_misc(root: str) -> None:
    res = {}
    # ownership of a pod-written file
    p = os.path.join(root, f"owned-by-uid-{os.getuid()}.yaml")
    atomic_write(p, "who: pod\n")
    st = os.stat(p)
    res["pod_view_of_pod_file"] = {"uid": st.st_uid, "gid": st.st_gid, "mode": oct(st.st_mode & 0o7777)}
    hf = os.path.join(root, "host-written.txt")
    if os.path.exists(hf):
        st = os.stat(hf)
        res["pod_view_of_host_file"] = {"uid": st.st_uid, "gid": st.st_gid, "mode": oct(st.st_mode & 0o7777)}
        try:
            with open(hf, "a") as f:
                f.write("appended by pod\n")
            res["pod_can_append_host_file"] = True
        except OSError as e:
            res["pod_can_append_host_file"] = repr(e)
    # symlinks created in the pod
    for name, target in [("pod-link-rel", "owned-by-uid-%d.yaml" % os.getuid()), ("pod-link-abs-out", "/etc/os-release")]:
        lp = os.path.join(root, name)
        if os.path.lexists(lp):
            os.unlink(lp)
        try:
            os.symlink(target, lp)
            res[f"created_{name}"] = True
        except OSError as e:
            res[f"created_{name}"] = repr(e)
    # symlinks created on the host
    for name in ["host-link-rel", "host-link-abs-out", "host-link-abs-in"]:
        lp = os.path.join(root, name)
        if os.path.lexists(lp):
            try:
                with open(lp) as f:
                    res[f"pod_reads_{name}"] = {"target": os.readlink(lp), "ok": True, "head": f.read(40)}
            except OSError as e:
                res[f"pod_reads_{name}"] = {"target": os.readlink(lp), "ok": False, "err": repr(e)}
    print(json.dumps(res))


def cmd_pong(din: str, dout: str, n: int, poll_ms: int) -> None:
    """Answer each host ping-<i>.yaml with pong-<i>.yaml (clock-free round-trip measurement)."""
    os.makedirs(din, exist_ok=True)
    os.makedirs(dout, exist_ok=True)
    print("READY", flush=True)
    done = 0
    end = time.time() + 120
    while done < n and time.time() < end:
        for i in range(done, n):
            if os.path.exists(os.path.join(din, f"ping-{i:03d}.yaml")):
                atomic_write(os.path.join(dout, f"pong-{i:03d}.yaml"), f"seq: {i}\n")
                done = i + 1
            else:
                break
        time.sleep(poll_ms / 1000)
    print(json.dumps({"answered": done}))


def cmd_subpath() -> None:
    res = {}
    try:
        res["read_config"] = open("/config/settings.yaml").read()
    except OSError as e:
        res["read_config"] = repr(e)
    try:
        open("/config/should-fail.txt", "w").write("x")
        res["write_config"] = "succeeded (unexpected)"
    except OSError as e:
        res["write_config"] = repr(e)
    try:
        atomic_write("/state/from-subpath-pod.yaml", "ok: true\n")
        res["write_state"] = "ok"
    except OSError as e:
        res["write_state"] = repr(e)
    res["state_listing"] = sorted(os.listdir("/state"))
    print(json.dumps(res))


if __name__ == "__main__":
    c, a = sys.argv[1], sys.argv[2:]
    if c == "write":
        cmd_write(a[0], int(a[1]), float(a[2]), a[3])
    elif c == "watch":
        cmd_watch(a[0], int(a[1]), float(a[2]), int(a[3]))
    elif c == "bulkwrite":
        cmd_bulkwrite(a[0], int(a[1]))
    elif c == "bulkcount":
        cmd_bulkcount(a[0], int(a[1]), float(a[2]))
    elif c == "misc":
        cmd_misc(a[0])
    elif c == "pong":
        cmd_pong(a[0], a[1], int(a[2]), int(a[3]))
    elif c == "subpath":
        cmd_subpath()
    elif c == "now":
        print(json.dumps(time.time()))
