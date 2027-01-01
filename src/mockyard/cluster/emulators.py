"""The `emulators` hub component: one Pod running every serve component (docs/serve.md).

One Deployment `mockyard-system/emulators` (strategy Recreate: never two pods projecting into
the same state folder), one container per entry of `mockyard.serve.components.COMPONENTS`
(plus `control`), all from the emulator image built by `mockyard.fetch.recipes`. Volumes:

    /mockyard/share/config   host share/config, read-only (subPath; the pod polls it)
    /mockyard/share/state    host share/state, read-write (subPath; what the host reads)
    /mockyard/mocks          the consumer's mocks folder, read-only (emptyDir without one)
    /var/lib/mockyard        emptyDir: journal and GHES repositories (pod-local on purpose)

Every process gets a Service of its own name (`control`, `ghes`, `mocks`, ...) with port 80 and
its native port. Hostnames (GHES's enterprise hostname, every project mock's hostnames, static
component hostnames) are CoreDNS aliases of those Services in the hub; in targets, of local
selector-less Services that forward to the hub's NodePorts (`emulators.expose_to_targets`).

Per-component extras (volumes, Secrets, env, arguments) are a small hook: `EXTRAS[name]`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard.cluster import env_ca
from mockyard.cluster.components.base import ComponentContext
from mockyard.cluster.kubectl import Kubectl, namespace_manifest
from mockyard.cluster.profiles import Profile
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.core.naming import CA_NAME, MANAGED_BY, MANAGED_BY_LABEL, SYSTEM_NAMESPACE
from mockyard.core.readiness import wait_until

if TYPE_CHECKING:
    from mockyard.cluster.handle import ClusterHandle
    from mockyard.core.ca import CA

log = logging.getLogger("mockyard")

NAMESPACE = SYSTEM_NAMESPACE
DEPLOYMENT = "emulators"
CONTROL = "control"
CONTROL_PORT = 7300
SHARE = "/mockyard/share"
MOCKS = "/mockyard/mocks"
DATA = "/var/lib/mockyard"
LABELS = {MANAGED_BY_LABEL: MANAGED_BY, "app.kubernetes.io/name": "mockyard-emulators"}
GENERATION_FILE = ".generation"
TLS_NODE_PORT_OFFSET = 100
"""A component's HTTPS NodePort in the hub is its HTTP one plus this (ghes 30401)."""


def https_port(port: int) -> int:
    """The component's HTTPS port: serve/tls.py `https_port` (not imported: it loads uvicorn
    into every CLI command)."""
    return port + 100


def service_fqdn(name: str) -> str:
    return f"{name}.{NAMESPACE}.svc.cluster.local"


@dataclass(frozen=True)
class ContainerExtras:
    """What a component adds to its container and to the Pod."""

    args: tuple[str, ...] = ()
    env: tuple[dict[str, Any], ...] = ()
    volume_mounts: tuple[dict[str, Any], ...] = ()
    volumes: tuple[dict[str, Any], ...] = ()
    ports: tuple[tuple[str, int], ...] = ()
    """Extra named ports of the container, also on the component's Service."""


@dataclass(frozen=True)
class EmulatorComponent:
    name: str
    port: int
    hostnames: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    """More Service ports that reach the component's port (mocks: the ports mocks claim with
    `hostnames: [host:port]`), in the hub and in the target alias Services."""
    tls_ports: tuple[int, ...] = ()
    """More Service ports that reach the component's HTTPS port (mocks: the ports mocks claim
    with `hostnames: ['https://host:port']`); 443 always does."""


@dataclass(frozen=True)
class EmulatorPlan:
    image: str
    components: tuple[EmulatorComponent, ...]
    mocks_mounted: bool
    skipped: dict[str, str] = field(default_factory=dict)
    """Registry entries left out, with the reason (e.g. GHES without ghes.yaml)."""
    options: dict[str, Any] = field(default_factory=dict)
    """Topology-derived settings the `EXTRAS` hooks read (e.g. `spinnaker_secret`)."""

    def component(self, name: str) -> EmulatorComponent | None:
        return next((c for c in self.components if c.name == name), None)

    @property
    def names(self) -> list[str]:
        return [c.name for c in self.components]


EXTRAS: dict[str, Callable[[EmulatorPlan], ContainerExtras]] = {}
"""Per-component hook, e.g. Spinnaker mounting its accounts kubeconfig Secret."""


# -- hostnames -------------------------------------------------------------------------------
def ghes_hostnames(config_dir: Path) -> list[str]:
    """The enterprise hostname first, then its subdomain-isolation names (`api.<hostname>`,
    `raw.<hostname>`, ...): all resolve to the emulator, so none reaches a real host."""
    path = config_dir / "ghes.yaml"
    if not path.is_file():
        return []
    from mockyard_emulators.ghes.config import load_config
    from mockyard_emulators.ghes.isolation import subdomain_hostnames

    host = load_config(path).enterprise.hostname.lower()
    return [host, *subdomain_hostnames(host)]


def mock_hostnames(mocks_dir: Path | None) -> dict[str, list[str]]:
    """Project mock name -> its hostnames (the name first), from each `mock.yaml`."""
    if mocks_dir is None or not mocks_dir.is_dir():
        return {}
    from mockyard.mocks.check import find_mock_folders
    from mockyard.mocks.spec import MockConfig, MockSpecError

    out: dict[str, list[str]] = {}
    for folder in find_mock_folders(mocks_dir):
        try:
            cfg = MockConfig.load(folder)
        except MockSpecError:
            out[folder.name] = [folder.name]  # broken manifest: the host reports it
            continue
        out[cfg.name] = list(cfg.hostnames)
    return out


def mock_ports(mocks_dir: Path | None, *, tls: bool = False) -> list[int]:
    """The ports besides 80 that project mocks claim (`hostnames: [host:port]`), or with
    `tls` besides 443 (`hostnames: ['https://host:port']`)."""
    from mockyard.mocks.check import claimed_ports

    return claimed_ports(mocks_dir, tls=tls)


DYNAMIC_HOSTNAMES: dict[str, Callable[[Path, Path | None], list[str]]] = {
    "ghes": lambda config, mocks: ghes_hostnames(config),
    "mocks": lambda config, mocks: [h for hs in mock_hostnames(mocks).values() for h in hs],
}


# -- plan ------------------------------------------------------------------------------------
def plan(
    image: str,
    config_dir: Path,
    mocks_dir: Path | None,
    options: Mapping[str, Any] | None = None,
) -> EmulatorPlan:
    """Which registry components run, on which ports, answering which hostnames."""
    from mockyard.serve.components import COMPONENTS

    comps, skipped = [], {}
    for name, spec in COMPONENTS.items():
        if "config" in spec.needs and spec.config_sections:
            if not any((config_dir / s.rstrip("/")).exists() for s in spec.config_sections):
                skipped[name] = f"no {' or '.join(spec.config_sections)} in the config folder"
                continue
        if "mocks" in spec.needs and mocks_dir is None:
            skipped[name] = "no mocks folder (mounts.mocks)"
            continue
        dynamic = DYNAMIC_HOSTNAMES.get(name)
        hosts = list(spec.hostnames) + (dynamic(config_dir, mocks_dir) if dynamic else [])
        port = spec.default_port()
        ports = tuple(p for p in mock_ports(mocks_dir) if p != port) if name == "mocks" else ()
        tls = tuple(p for p in mock_ports(mocks_dir, tls=True)
                    if p not in {port, https_port(port), *ports}) if name == "mocks" else ()
        comps.append(EmulatorComponent(name, port, tuple(dict.fromkeys(hosts)), ports, tls))
    return EmulatorPlan(image, tuple(comps), mocks_dir is not None, skipped, dict(options or {}))


# -- manifests -------------------------------------------------------------------------------
def _probe(port: int) -> dict[str, Any]:
    return {
        "httpGet": {"path": "/healthz", "port": port},
        "periodSeconds": 2,
        "failureThreshold": 3,
    }


def _container(name: str, port: int, args: list[str], plan_: EmulatorPlan,
               tls: bool = False) -> dict[str, Any]:
    extras = EXTRAS[name](plan_) if name in EXTRAS else ContainerExtras()
    mounts = [
        {"name": "share", "mountPath": f"{SHARE}/config", "subPath": "config", "readOnly": True},
        {"name": "share", "mountPath": f"{SHARE}/state", "subPath": "state"},
        {"name": "mocks", "mountPath": MOCKS, "readOnly": True},
        {"name": "data", "mountPath": DATA},
        *([{"name": "ca", "mountPath": env_ca.MOUNT, "readOnly": True}] if tls else []),
        *extras.volume_mounts,
    ]
    tls_args = ["--ca-dir", env_ca.MOUNT] if tls else []
    return {
        "name": name,
        "image": plan_.image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python", "-m", "mockyard.serve"],
        "args": [*args, *tls_args, *extras.args],
        "env": [{"name": "PYTHONUNBUFFERED", "value": "1"}, *extras.env],
        "ports": [{"name": "http", "containerPort": port},
                  *([{"name": "https", "containerPort": https_port(port)}] if tls else []),
                  *({"name": n, "containerPort": p} for n, p in extras.ports)],
        "readinessProbe": _probe(port),
        "volumeMounts": mounts,
        "resources": {"requests": {"cpu": "20m", "memory": "64Mi"}},
    }


def manifests(plan_: EmulatorPlan, ca: CA | None = None) -> list[dict[str, Any]]:
    """The emulator Pod's Deployment, its Services and, with the environment `ca`, Secret
    `mockyard-ca` mounted by every component (`--ca-dir`; docs/tls.md)."""
    control_args = [
        CONTROL,
        "--host",
        "0.0.0.0",
        "--port",
        str(CONTROL_PORT),
        "--state",
        f"{SHARE}/state",
        "--config",
        f"{SHARE}/config",
        "--journal",
        f"{DATA}/journal.jsonl",
        "--expect",
        ",".join(plan_.names),
    ]
    containers = [_container(CONTROL, CONTROL_PORT, control_args, plan_)]
    for c in plan_.components:
        args = [
            c.name,
            "--host",
            "0.0.0.0",
            "--port",
            str(c.port),
            "--control",
            f"http://127.0.0.1:{CONTROL_PORT}",
            "--config",
            f"{SHARE}/config",
            "--data",
            f"{DATA}/{c.name}",
            "--mocks",
            MOCKS,
        ]
        containers.append(_container(c.name, c.port, args, plan_, tls=ca is not None))
    extra_volumes = [
        v for c in [CONTROL, *plan_.names] if c in EXTRAS for v in EXTRAS[c](plan_).volumes
    ]
    mocks_volume: dict[str, Any] = (
        {"name": "mocks", "hostPath": {"path": MOCKS, "type": "Directory"}}
        if plan_.mocks_mounted
        else {"name": "mocks", "emptyDir": {}}
    )
    ca_volume = [{"name": "ca", "secret": {"secretName": CA_NAME, "defaultMode": 0o400}}]
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": DEPLOYMENT, "namespace": NAMESPACE, "labels": dict(LABELS)},
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": dict(LABELS)},
            "template": {
                "metadata": {"labels": dict(LABELS), **({"annotations": {
                    env_ca.FINGERPRINT: ca.fingerprint}} if ca is not None else {})},
                "spec": {
                    "terminationGracePeriodSeconds": 15,
                    "containers": containers,
                    "volumes": [
                        {"name": "share", "hostPath": {"path": SHARE, "type": "Directory"}},
                        mocks_volume,
                        {"name": "data", "emptyDir": {}},
                        *(ca_volume if ca is not None else []),
                        *extra_volumes,
                    ],
                },
            },
        },
    }
    services = [_service(CONTROL, CONTROL_PORT, EXTRAS[CONTROL](plan_).ports
                         if CONTROL in EXTRAS else ())]
    services += [
        _service(c.name, c.port, EXTRAS[c.name](plan_).ports if c.name in EXTRAS else (),
                 c.ports, c.tls_ports if ca is not None else None)
        for c in plan_.components
    ]
    secret = [env_ca.secret(ca)] if ca is not None else []
    return [namespace_manifest(NAMESPACE), *secret, deployment, *services]


def _service(name: str, port: int, extra: tuple[tuple[str, int], ...] = (),
             claimed: tuple[int, ...] = (),
             tls: tuple[int, ...] | None = None) -> dict[str, Any]:
    """Port 80 and the native port to `port`, `extra` as they are, `claimed` to `port`; with
    `tls` (None: no HTTPS) 443 and the `tls` ports to the HTTPS port (`port` + 100)."""
    taken = {80, port, *(q for _, q in extra)}
    https = [] if tls is None else [
        {"name": "https", "port": 443, "targetPort": https_port(port)},
        *({"name": f"t{p}", "port": p, "targetPort": https_port(port)} for p in tls
          if p not in taken | set(claimed) | {443})]
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": name,
            "namespace": NAMESPACE,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY},
        },
        "spec": {
            "selector": dict(LABELS),
            "ports": [
                {"name": "http", "port": 80, "targetPort": port},
                {"name": "native", "port": port, "targetPort": port},
                *({"name": n, "port": p, "targetPort": p} for n, p in extra),
                *({"name": f"p{p}", "port": p, "targetPort": port} for p in claimed
                  if p != port and p not in {q for _, q in extra}),
                *https,
            ],
        },
    }


def target_alias(name: str, hub_ip: str, node_port: int, ports: tuple[int, ...] = (),
                 tls_ports: tuple[int, ...] | None = None) -> list[dict[str, Any]]:
    """In a target: Service `<name>` (port 80 and the claimed `ports`, no selector) whose
    endpoint is the hub node's NodePort, so `http://<hostname>/` works there without a port in
    the URL (and `http://<hostname>:<claimed port>/` too). With `tls_ports` (None: no HTTPS)
    also 443 and those ports, to the hub's HTTPS NodePort (`node_port` + 100)."""
    meta = {"name": name, "namespace": NAMESPACE, "labels": {MANAGED_BY_LABEL: MANAGED_BY}}
    entries = [("http", 80, node_port), *((f"p{p}", p, node_port) for p in ports)]
    if tls_ports is not None:
        tls_node_port = node_port + TLS_NODE_PORT_OFFSET
        entries += [("https", 443, tls_node_port),
                     *((f"t{p}", p, tls_node_port) for p in tls_ports
                       if p not in {80, 443, *ports})]
    return [
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": dict(meta),
            "spec": {"ports": [{"name": n, "port": p, "targetPort": t} for n, p, t in entries]},
        },
        {
            "apiVersion": "v1",
            "kind": "Endpoints",
            "metadata": dict(meta),
            "subsets": [
                {"addresses": [{"ip": hub_ip}],
                 "ports": [{"name": n, "port": t} for n, _, t in entries]}
            ],
        },
    ]


# -- config sync -----------------------------------------------------------------------------
def _files(root: Path) -> dict[str, Path]:
    return {
        str(p.relative_to(root)): p
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != GENERATION_FILE
    }


def sync_config(
    source: Path | None, dest: Path, generated: Mapping[str, str | Path] | None = None
) -> bool:
    """Mirror `source` into `dest` (copy changed files, delete removed ones), add the
    `generated` files (relative path -> text, or a file to copy, e.g. a cached git bundle;
    written by Mockyard, never present in `source`), then bump `dest/.generation` so the pod's
    poll applies it. Returns True if anything changed."""
    dest.mkdir(parents=True, exist_ok=True)
    want: dict[str, Path | str] = dict(_files(source)) if source is not None else {}
    if source is not None:
        # A generated path must not exist as a file or folder in the consumer's folder.
        for rel in generated or {}:
            if (source / rel).exists() and rel not in want:
                want[rel] = source / rel
    clash = sorted(set(want) & set(generated or {}))
    if clash:
        raise MockyardError(
            f"config folder {source} has {', '.join(clash)}, which Mockyard generates from "
            "the topology",
            hint="remove the file from the config folder (or the section from the topology)",
        )
    want.update(generated or {})
    have = _files(dest)
    changed = False
    for rel, src in want.items():
        dst = dest / rel
        if rel in have and _same(src, dst):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.tmp")
        if isinstance(src, str):
            tmp.write_bytes(src.encode())
        else:
            shutil.copyfile(src, tmp)
            shutil.copymode(src, tmp)  # the executable bit seeds GHES file modes (100755)
        os.replace(tmp, dst)
        changed = True
    for rel in set(have) - set(want):
        (dest / rel).unlink()
        changed = True
    for d in sorted((p for p in dest.rglob("*") if p.is_dir()), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    gen = dest / GENERATION_FILE
    if changed or not gen.exists():
        gen.write_text(f"{time.time_ns()}\n")
    return changed


def unsynced(source: Path | None, dest: Path, added: Mapping[str, str | Path] | None = None, *,
             budget: float = 0.4) -> list[str]:
    """Files that changed in `source` (or in `added`, more files `sync_config` puts in `dest`)
    since `dest` was last synced, without writing anything. A test session asks at its start
    (testing/backend.py), so it is quick: files not touched since then are not read, unless a
    folder was (a folder renamed into place keeps its files' times), and those only until
    `budget` seconds are spent (the rest counts as unchanged, with a warning)."""
    end = time.monotonic() + budget
    gen = dest / GENERATION_FILE
    synced = gen.stat().st_mtime_ns if gen.is_file() else 0
    more = added or {}
    first, rest, folder_touched = list(more), [], False
    for rel, touched, is_file in _changes(source, synced) if source else ():
        if is_file:
            (first if touched else rest).append(rel)
        else:
            folder_touched = folder_touched or touched
    have = {rel for rel, _, is_file in _changes(dest, synced) if is_file}

    def differs(rel: str) -> bool:
        src = more[rel] if rel in more or source is None else source / rel
        return rel not in have or not _same(src, dest / rel)

    out = [rel for rel in first if differs(rel)]
    unread = 0
    for rel in rest:
        if rel not in have:
            out.append(rel)
        elif folder_touched and time.monotonic() >= end:
            unread += 1
        elif folder_touched and differs(rel):
            out.append(rel)
    if unread:
        log.warning("%s: %d of %d files were not compared with what runs (stopped after %.1f s); "
                    "if one of them changed, run `mockyard config push`", source, unread,
                    len(first) + len(rest), budget)
    return sorted(out) + sorted(have - {*first, *rest})


def _changes(root: Path, since: int) -> Iterator[tuple[str, bool, bool]]:
    """(relative path, changed at or after `since`, is a file) of what `_files` lists and of
    the folders. By ctime: `mv` and `cp -p` keep an old mtime."""
    skip = len(os.path.join(root, ""))
    for folder, _, files in os.walk(root):
        yield folder[skip:], os.stat(folder).st_ctime_ns >= since, False
        for name in files:
            path = os.path.join(folder, name)
            with contextlib.suppress(FileNotFoundError):  # a dangling symlink
                if name != GENERATION_FILE:
                    yield path[skip:], os.stat(path).st_ctime_ns >= since, True


def _same(src: Path | str, dst: Path) -> bool:
    if isinstance(src, str):
        return dst.read_bytes() == src.encode()
    s, d = src.stat(), dst.stat()
    if s.st_size != d.st_size or (s.st_mode & 0o111 != 0) != (d.st_mode & 0o111 != 0):
        return False
    with src.open("rb") as a, dst.open("rb") as b:
        while True:
            x, y = a.read(1 << 20), b.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


# -- health ----------------------------------------------------------------------------------
def control_health(kubectl: Kubectl, *, timeout: float = 15) -> dict[str, Any]:
    """`GET /healthz` of control through the API server's Service proxy (no port-forward)."""
    res = kubectl.run(
        "get",
        "--raw",
        f"/api/v1/namespaces/{NAMESPACE}/services/{CONTROL}:http/proxy/healthz",
        timeout=timeout,
        check=False,
    )

    try:
        return dict(json.loads(res.stdout or res.stderr or "{}"))
    except ValueError:
        return {"ok": False, "error": (res.stderr or res.stdout).strip()[:300]}


def control_post(kubectl: Kubectl, path: str, body: str = "{}") -> dict[str, Any]:
    """POST to control through the API server's Service proxy (`kubectl create --raw`)."""
    res = kubectl.run(
        "create",
        "--raw",
        f"/api/v1/namespaces/{NAMESPACE}/services/{CONTROL}:http/proxy{path}",
        "-f",
        "-",
        input=body,
        timeout=60,
        check=False,
    )
    try:
        return dict(json.loads(res.stdout or "{}"))
    except ValueError:
        return {"error": (res.stderr or res.stdout).strip()[:300]}


def rejected_config(reconcile: Mapping[str, Any]) -> list[str]:
    """What control's `/__admin/reconcile` answer says was rejected (the component keeps its
    last good config): one line per component and error, naming the sections."""
    statuses = dict(reconcile.get("components") or {})
    if reconcile.get("control"):
        statuses["control"] = reconcile["control"]
    out: list[str] = []
    for component, status in sorted(statuses.items()):
        by_error: dict[str, list[str]] = {}
        sections = status.get("sections") if isinstance(status, Mapping) else None
        for name, section in sorted((sections or {}).items()):
            if section and section.get("status") == "rejected":
                by_error.setdefault(str(section.get("error")), []).append(name)
        out += [f"{component} ({', '.join(names)}): {error}" for error, names in by_error.items()]
    return out


class Emulators:
    """Cluster component installed into the hub when `emulators.enabled`."""

    name = "emulators"
    after: tuple[str, ...] = ("istio", "argo-rollouts")

    def check(self, profile: Profile) -> None:
        pass

    def images(self, profile: Profile) -> list[str]:
        return []  # the emulator image is built by a recipe, not pulled (see provision)

    def _plan(self, ctx: ComponentContext) -> EmulatorPlan:
        plan_ = ctx.options.get("emulators")
        if not isinstance(plan_, EmulatorPlan):
            raise MockyardError("emulators: no plan in the component context (internal error)")
        return plan_

    def install(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        cluster.kubectl.apply(manifests(self._plan(ctx), ctx.options.get("tls_ca")),
                              server_side=True)

    def wait_ready(self, cluster: ClusterHandle, ctx: ComponentContext) -> None:
        k = cluster.kubectl
        with timing.span("rollout", cluster=cluster.key) as s:
            k.rollout_status(f"deployment/{DEPLOYMENT}", namespace=NAMESPACE, timeout=300)
            if timing.active() is not None:
                s.detail.update(pod_timeline(k))
        last: dict[str, Any] = {}

        def healthy() -> bool:
            nonlocal last
            last = control_health(k)
            return bool(last.get("ok"))

        try:
            with timing.span("healthy", cluster=cluster.key):
                wait_until(healthy, timeout=120, interval=1.0, what="emulators healthy")
        except MockyardError:
            raise MockyardError(
                f"emulators not healthy: {str(last)[:500]}",
                hint="look at `mockyard kubectl hub -- -n mockyard-system logs deploy/emulators "
                "--all-containers`",
            ) from None


def pod_timeline(k: Kubectl) -> dict[str, Any]:
    """When each container of the emulator Pod started, and when the Pod was scheduled and
    Ready, in seconds after the Pod was created (the API's one-second resolution), for the
    timings (docs/performance.md). Best effort: {} when it cannot be read."""
    from datetime import datetime

    def ts(text: str | None) -> float | None:
        if not text:
            return None
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()

    try:
        pods = k.get_json("pods", "-l", ",".join(f"{a}={b}" for a, b in LABELS.items()),
                          namespace=NAMESPACE, timeout=15).get("items", [])
    except MockyardError:
        return {}
    live = [p for p in pods if not (p.get("metadata") or {}).get("deletionTimestamp")]
    if not live:
        return {}
    pod = max(live, key=lambda p: p["metadata"].get("creationTimestamp", ""))
    created = ts(pod["metadata"].get("creationTimestamp"))
    if created is None:
        return {}
    out: dict[str, Any] = {}
    for c in (pod.get("status") or {}).get("conditions") or []:
        at = ts(c.get("lastTransitionTime"))
        if at is not None and c.get("type") in ("PodScheduled", "Ready"):
            out[f"pod_{c['type'].lower()}_s"] = round(at - created, 1)
    started = {}
    for cs in (pod.get("status") or {}).get("containerStatuses") or []:
        at = ts(((cs.get("state") or {}).get("running") or {}).get("startedAt"))
        if at is not None:
            started[cs["name"]] = round(at - created, 1)
    if started:
        out["container_started_s"] = started
    return out


def emulator_variables(plan_: EmulatorPlan, mocks: Mapping[str, Sequence[str]]) -> dict[str, str]:
    """`${...}` variables for hub_setup and target_setup."""
    v = {
        "emulators.image": plan_.image,
        "emulators.namespace": NAMESPACE,
        "control.url": f"http://{service_fqdn(CONTROL)}",
    }
    for c in plan_.components:
        host = next((h for h in c.hostnames if "." in h), c.hostnames[0] if c.hostnames else "")
        if c.name == "mocks":
            continue
        v[f"{c.name}.hostname"] = host or service_fqdn(c.name)
        v[f"{c.name}.url"] = f"http://{host or service_fqdn(c.name)}"
    if plan_.component("ghes"):
        v["ghes.api_url"] = v["ghes.url"] + "/api/v3"
    for name, hosts in mocks.items():
        v[f"mocks.{name}.host"] = hosts[0]
        v[f"mocks.{name}.url"] = f"http://{hosts[0]}"
    return v
