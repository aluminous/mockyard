"""`Environment` side of `mockyard dev`: takeover, restore, discovery and status checks.

Planning is in `mockyard.cluster.devtakeover`, the laptop process side in `mockyard.cli.dev`.
Everything needed to restore lives in the cluster (the Deployment's annotation), so `restore`
works from any shell, after a crash and after a reboot; the local session folder
(`.mockyard/<env>/dev/<cluster>/<namespace>/<name>/`) only adds liveness (a lock the running
`mockyard dev` holds) and the files written for the laptop process.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import shutil
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mockyard.cluster import devtakeover as dt
from mockyard.cluster.env_base import EnvironmentBase
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.status import Check
from mockyard.core.errors import CommandError, MockyardError

log = logging.getLogger("mockyard")

SESSION_FILE = "dev.json"
LOCK_FILE = "dev.lock"


# ----------------------------------------------------------------------------- local session


def lock_alive(session_dir: Path) -> bool | None:
    """True while a `mockyard dev` process holds the session lock, False when the lock is free,
    None when this machine has no session folder for it."""
    path = session_dir / LOCK_FILE
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


class SessionLock:
    """Held by `mockyard dev` for as long as it runs (released by the kernel on any exit)."""

    def __init__(self, session_dir: Path) -> None:
        self.path = session_dir / LOCK_FILE
        self.fd: int | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def read_session(session_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((session_dir / SESSION_FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_session(session_dir: Path, data: dict[str, Any]) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(session_dir, 0o700)
    tmp = session_dir / (SESSION_FILE + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, session_dir / SESSION_FILE)


def update_session(session_dir: Path, **changes: Any) -> None:
    data = read_session(session_dir)
    data.update(changes)
    write_session(session_dir, data)


def clean_session(session_dir: Path) -> list[str]:
    """Remove what the session wrote for the laptop process (copies of Secrets, the env file
    it was asked to write, the agent's state); keeps the folder's logs. Returns what it
    removed."""
    data = read_session(session_dir)
    removed = []
    for rel in ("files", "agent"):
        p = session_dir / rel
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
            removed.append(str(p))
    env_file = data.get("env_file")
    if env_file:
        p = Path(env_file)
        if p.is_file() and p.read_text(errors="replace").startswith(ENV_FILE_MARK):
            p.unlink()
            removed.append(str(p))
    for name in (SESSION_FILE, "token"):
        p = session_dir / name
        if p.exists():
            p.unlink()
    return removed


ENV_FILE_MARK = "# written by mockyard dev"


# ----------------------------------------------------------------------------- cluster ops


def _json(k: Kubectl, *args: str, timeout: float = 30) -> dict[str, Any]:
    res = k.run(*args, "-o", "json", timeout=timeout, check=False)
    if not res.ok or not res.stdout.strip():
        return {}
    try:
        return dict(res.json())
    except ValueError:
        return {}


def _items(k: Kubectl, *args: str) -> list[dict[str, Any]]:
    return list(_json(k, "get", *args).get("items") or [])


def bridge_health(k: Kubectl, namespace: str, bridge: str, port: int
                  ) -> tuple[bool | None, dict[str, Any] | None]:
    """(bridge Pod Ready, the server's /healthz) through the API server's pod proxy; (False,
    None) when the Pod is gone."""
    pod = k.get_optional("pod", bridge, namespace=namespace, timeout=20)
    if pod is None:
        return False, None
    conds = (pod.get("status") or {}).get("conditions") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
    if not ready:
        return False, None
    res = k.run("get", "--raw",
                f"/api/v1/namespaces/{namespace}/pods/{bridge}:{port}/proxy/healthz",
                timeout=15, check=False)
    if not res.ok:
        return True, None
    try:
        return True, dict(json.loads(res.stdout))
    except ValueError:
        return True, None


@dataclass
class RestoreResult:
    workload: str
    replicas: int | None
    seconds: float
    deleted: list[str] = field(default_factory=list)
    found: bool = True


def restore(k: Kubectl, namespace: str, name: str, *, timeout: float = 300,
            say: Callable[[str], None] = lambda _m: None) -> RestoreResult:
    """Give the Deployment back: scale to the recorded replicas, wait until it is Ready, delete
    the bridge objects, remove the record. Idempotent; works from any machine."""
    t0 = time.monotonic()
    target = f"deployment/{name}"
    deploy = k.get_optional("deployment", name, namespace=namespace, timeout=30)
    record = dt.record_of(deploy) if deploy is not None else None
    replicas: int | None = None
    if deploy is not None and record is not None:
        replicas = record.replicas
        current = int((deploy.get("spec") or {}).get("replicas", 1) or 0)
        if current != replicas:
            say(f"scaling {namespace}/{name} back to {replicas} replica(s)")
            k.run("scale", target, f"--replicas={replicas}", "-n", namespace, timeout=60)
        if replicas > 0:
            k.rollout_status(target, namespace=namespace, timeout=timeout)
    deleted = []
    leftovers = _items(k, "pods,secrets,configmaps", "-n", namespace, "-l",
                       f"{dt.BRIDGE_LABEL}={name}")
    if leftovers:
        k.run("delete", "pods,secrets,configmaps", "-n", namespace, "-l",
              f"{dt.BRIDGE_LABEL}={name}", "--ignore-not-found", "--wait=true",
              "--timeout=60s", timeout=90)
        deleted = [f"{o.get('kind', '?').lower()}/{(o.get('metadata') or {}).get('name')}"
                   for o in leftovers]
    if deploy is not None and record is not None:
        k.run("patch", target, "-n", namespace, "--type=merge", "-p",
              json.dumps(dt.record_patch(None)), timeout=30)
    return RestoreResult(f"{namespace}/{name}", replicas, time.monotonic() - t0, deleted,
                         found=record is not None or bool(leftovers))


def wait_pods_gone(k: Kubectl, namespace: str, selector: dict[str, str], *,
                   timeout: float = 120) -> None:
    """Until no pod of the Deployment (selector, not the bridge) exists."""
    sel = ",".join(f"{k_}={v}" for k_, v in sorted(selector.items()))
    sel += f",!{dt.BRIDGE_LABEL}"
    deadline = time.monotonic() + timeout
    while True:
        pods = _items(k, "pods", "-n", namespace, "-l", sel)
        if not pods:
            return
        if time.monotonic() > deadline:
            names = ", ".join((p.get("metadata") or {}).get("name", "?") for p in pods)
            raise MockyardError(f"the application's pods did not stop within {timeout:.0f}s: "
                                f"{names}")
        time.sleep(0.5)


# ----------------------------------------------------------------------------- discovery


@dataclass
class Takeover:
    cluster: str
    namespace: str
    name: str
    record: dt.TakeoverRecord
    live: dt.Liveness
    here: bool
    stop: str
    agent: dict[str, Any] | None = None

    @property
    def line(self) -> str:
        return dt.status_line(self.namespace, self.name, self.live, here=self.here,
                              stop=self.stop)

    def to_dict(self) -> dict[str, Any]:
        return {"cluster": self.cluster, "namespace": self.namespace, "name": self.name,
                "state": self.live.state, "detail": self.live.detail, "line": self.line,
                "stop": self.stop, "record": json.loads(self.record.to_json()),
                "agent": self.agent}


class DevMixin(EnvironmentBase):
    """Takeovers by `mockyard dev`, as `Environment` methods."""

    def dev_dir(self, cluster: str, namespace: str, name: str) -> Path:
        return self.layout.root / "dev" / cluster / namespace / name

    def dev_takeovers(self, *, cluster: str | None = None, probe: bool = True
                      ) -> list[Takeover]:
        """Every Deployment taken over in the environment (or one cluster), with liveness.
        `probe=False` skips the bridge's /healthz (faster; agent unknown)."""
        out: list[Takeover] = []
        handles = [self.cluster(cluster)] if cluster else list(self.clusters.values())
        for h in handles:
            if not h.kubeconfig.is_file():
                continue
            try:
                deploys = _items(h.kubectl, "deployments", "--all-namespaces", "-l",
                                 dt.ANNOTATION)
            except CommandError:
                continue
            for d in deploys:
                rec = dt.record_of(d)
                if rec is None:
                    continue
                meta = d.get("metadata") or {}
                out.append(self._takeover(h, str(meta.get("namespace")), str(meta.get("name")),
                                          rec, probe=probe))
        return out

    def _takeover(self, h: ClusterHandle, namespace: str, name: str,
                  rec: dt.TakeoverRecord, *, probe: bool = True,
                  holding_lock: bool = False) -> Takeover:
        """`holding_lock`: the caller is a `mockyard dev` that holds this workload's session
        lock, so the process recorded in the session folder is gone."""
        here = rec.host == socket.gethostname()
        local = self.dev_dir(h.key, namespace, name)
        alive: bool | None = None
        if read_session(local).get("session") == rec.session:
            alive = False if holding_lock else lock_alive(local)
        if alive is None and here:
            alive = _pid_alive(rec.pid)
        ready, health = (bridge_health(h.kubectl, namespace, rec.bridge, rec.agent_port)
                         if probe else (None, None))
        agent = (health or {}).get("agent")
        if not probe and alive is not False:
            agent = {"unknown": True}
        live = dt.judge(rec, this_host=socket.gethostname(), process_alive=alive,
                        agent=agent, bridge_ready=ready)
        stop = dt.stop_command(name, namespace, h.key, self.topology.hub_key)
        return Takeover(h.key, namespace, name, rec, live, here, stop,
                        agent if isinstance(agent, dict) and "unknown" not in agent else None)

    def dev_checks(self, h: ClusterHandle) -> list[Check]:
        """`status`: one check per taken-over Deployment of this cluster (none otherwise), and
        one for a bridge Pod left behind without its record."""
        checks = []
        found = self.dev_takeovers(cluster=h.key)
        for t in found:
            checks.append(Check(f"dev {t.namespace}/{t.name}", dt.check_level(t.live), t.line))
        names = {(t.namespace, t.name) for t in found}
        try:
            pods = _items(h.kubectl, "pods", "--all-namespaces", "-l", dt.BRIDGE_LABEL)
        except CommandError:
            pods = []
        for p in pods:
            meta = p.get("metadata") or {}
            ns, owner = meta.get("namespace"), (meta.get("labels") or {}).get(dt.BRIDGE_LABEL)
            if (ns, owner) not in names:
                stop = dt.stop_command(str(owner), str(ns), h.key, self.topology.hub_key)
                checks.append(Check(f"dev {ns}/{owner}", "fail",
                                    f"bridge pod {ns}/{meta.get('name')} is left over without "
                                    f"its takeover record: stale: run `{stop}`"))
        return checks

    def dev_restore(self, cluster: str, namespace: str, name: str, *, timeout: float = 300,
                    say: Callable[[str], None] = lambda _m: None) -> RestoreResult:
        h = self.cluster(cluster)
        res = restore(h.kubectl, namespace, name, timeout=timeout, say=say)
        clean_session(self.dev_dir(cluster, namespace, name))
        return res

    def dev_restore_stale(self) -> list[str]:
        """At the start of `up`/`wire`: restore every takeover whose `mockyard dev` is gone
        (stale, or parked by `--keep`) and remove bridge objects without a record. Active
        takeovers are kept. Returns one line per restored workload."""
        lines = []
        for t in self.dev_takeovers():
            if t.live.state in ("active", "connecting"):
                log.info("keeping %s: %s", f"{t.namespace}/{t.name}", t.line)
                continue
            log.info("restoring %s/%s (%s)", t.namespace, t.name, t.live.detail)
            res = self.dev_restore(t.cluster, t.namespace, t.name)
            lines.append(f"restored {t.namespace}/{t.name} in {t.cluster} "
                         f"({res.replicas} replica(s), {res.seconds:.1f}s): {t.live.detail}")
        for h in self.clusters.values():
            if not h.kubeconfig.is_file():
                continue
            with contextlib.suppress(CommandError):
                for p in _items(h.kubectl, "pods", "--all-namespaces", "-l", dt.BRIDGE_LABEL):
                    meta = p.get("metadata") or {}
                    ns = str(meta.get("namespace"))
                    owner = str((meta.get("labels") or {}).get(dt.BRIDGE_LABEL))
                    d = h.kubectl.get_optional("deployment", owner, namespace=ns)
                    if d is None or dt.record_of(d) is None:
                        restore(h.kubectl, ns, owner)
                        lines.append(f"removed the left-over bridge pod of {ns}/{owner}")
        for line in lines:
            log.info("%s", line)
        return lines

    def dev_reassert(self) -> list[str]:
        """After `up`/`wire` re-applied the manifests: an active takeover's Deployment is scaled
        back to 0 if the re-apply scaled it up."""
        lines = []
        for t in self.dev_takeovers(probe=False):
            h = self.cluster(t.cluster)
            d = h.kubectl.get_optional("deployment", t.name, namespace=t.namespace)
            if d is None:
                continue
            if int((d.get("spec") or {}).get("replicas", 1) or 0) != 0:
                h.kubectl.run("scale", f"deployment/{t.name}", "--replicas=0", "-n",
                              t.namespace, timeout=60)
                lines.append(f"{t.namespace}/{t.name} stays taken over by mockyard dev "
                             f"(pid {t.record.pid}): scaled back to 0 after the re-apply")
        for line in lines:
            log.info("%s", line)
        return lines


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
