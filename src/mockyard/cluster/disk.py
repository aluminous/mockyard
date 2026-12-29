"""Free disk space: the host's, the Kind nodes', the runtime's (`status`, `doctor`).

Three disks matter, and on macOS they are not the same one:

* the host filesystem holding the environment folder (`.mockyard/<env>`: kubeconfigs, the
  synced config and state) and the fetch cache;
* the filesystem of each Kind node (`/var`: containerd's images, the pods' writable layers
  and emptyDirs, etcd). On macOS it lies inside the container engine's VM; every node of that
  VM shares it;
* what Jenkins measures itself (`mockyard.jenkins.diagnose`, shown as `jenkins disk`).

Thresholds: Jenkins takes a node offline when the disk under its home has no more than its
`freeSpaceThreshold` free (default 1 GiB, hudson.node_monitors.AbstractDiskSpaceMonitor in
Jenkins 2.479.1) and warns below twice that; its home is an emptyDir, so the node's disk.
Hence warn below 2 GiB everywhere, fail at 1 GiB on a node that runs Jenkins. Nothing else
has a hard limit (Kind sets the kubelet's eviction thresholds to 0%): without Jenkins, and
on the host, the failure point is 512 MiB, where image pulls and etcd writes are about to
fail.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.status import Check
from mockyard.core.errors import MockyardError

MIB = 1024**2
GIB = 1024**3
WARN_BELOW = 2 * GIB
JENKINS_OFFLINE_AT = GIB
"""Jenkins' default `freeSpaceThreshold`; a project's Configuration as Code may set another
(the `jenkins disk` check reports the one in force)."""
FAIL_AT = 512 * MIB
MIB_PER_CLUSTER = 1300
"""Disk a cluster takes in the runtime after `up`: 1.8 GiB for one, 3.8 GiB for three were
measured (docs/performance.md)."""
NODE_PATHS = ("/var/lib/kubelet", "/var/lib/containerd")
RUNTIME_PATHS = ("/var/lib/containers", "/var/lib/docker", "/var")
JENKINS_BREAKS = ("Jenkins marks its nodes offline at 1 GiB free (its default threshold) and "
                  "builds then wait in the queue")
FULL_BREAKS = "image pulls, pod writes and etcd fail on a full disk"
HOST_BREAKS = ("Mockyard cannot write kubeconfigs, synced config or cached artifacts on a full "
               "disk, and on macOS the container VM's disk cannot grow")


@dataclass(frozen=True)
class Space:
    path: str
    free: int
    total: int


def human(n: int) -> str:
    return f"{n / GIB:.1f} GiB" if n >= GIB else f"{n // MIB} MiB"


def parse_df(text: str) -> list[Space]:
    """`df -Pk` output (1024-blocks): one Space per data line, named by its mount point."""
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 6 and parts[1].isdigit() and parts[3].isdigit():
            out.append(Space(parts[5], int(parts[3]) * 1024, int(parts[1]) * 1024))
    return out


def usage(path: Path) -> tuple[int, Space]:
    """(device, space) of the filesystem holding `path`, through its nearest existing
    parent."""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    u = shutil.disk_usage(probe)
    return os.stat(probe).st_dev, Space(str(path), u.free, u.total)


def level(free: int, fail_at: int) -> str:
    return "fail" if free <= fail_at else "warn" if free < WARN_BELOW else "ok"


def space_check(name: str, where: str, space: Space, *, fail_at: int, breaks: str,
                remedy: str = "") -> Check:
    lvl = level(space.free, fail_at)
    detail = f"{human(space.free)} free of {human(space.total)} on {where}"
    if lvl == "fail":
        detail += f", at or below {human(fail_at)}: {breaks}{remedy}"
    elif lvl == "warn":
        detail += f", below {human(WARN_BELOW)}: {breaks}{remedy}"
    return Check(name, lvl, detail)  # type: ignore[arg-type]


def host_checks(folders: Sequence[tuple[str, Path]]) -> list[Check]:
    """One `disk (host)` check per host filesystem under `folders` (what, path): folders on
    the same filesystem share a check."""
    seen: dict[int, tuple[list[str], Space]] = {}
    out = []
    for what, path in folders:
        try:
            dev, space = usage(path)
        except OSError as e:
            out.append(Check("disk (host)", "warn", f"cannot read the free space of {path} "
                             f"({what}): {e}"))
            continue
        seen.setdefault(dev, ([], space))[0].append(f"{what} {path}")
    for names, space in seen.values():
        out.append(space_check("disk (host)", f"the host filesystem of {', '.join(names)}",
                               space, fail_at=FAIL_AT, breaks=HOST_BREAKS))
    return out


def prune_hint(engine: ContainerEngine) -> str:
    return (f"; free space where the containers run: `{engine.binary} image prune`, `mockyard "
            "down` of environments no longer needed, or a larger VM disk")


def node_check(engine: ContainerEngine, node: str, *, jenkins: bool,
               pressure: bool = False) -> Check:
    """`disk`: the free space of a running Kind node's `/var` (one `exec df`), failing where
    Jenkins (when this node runs it) stops; `pressure`: the kubelet reports DiskPressure."""
    try:
        spaces = parse_df(engine.exec(node, ["df", "-Pk", *NODE_PATHS], timeout=20).stdout)
    except MockyardError as e:
        spaces, why = [], e.message.splitlines()[0]
    else:
        why = "no df output"
    if pressure and not spaces:
        return Check("disk", "fail", "the kubelet reports DiskPressure: pods are evicted and "
                     "new ones not scheduled" + prune_hint(engine))
    if not spaces:
        return Check("disk", "warn", f"cannot read the free space of node {node}: {why}")
    space = min(spaces, key=lambda s: s.free)
    c = space_check("disk", f"the node's {space.path} (images, pod storage"
                    f"{', Jenkins home' if jenkins else ''})", space,
                    fail_at=JENKINS_OFFLINE_AT if jenkins else FAIL_AT,
                    breaks=JENKINS_BREAKS if jenkins else FULL_BREAKS,
                    remedy=prune_hint(engine))
    if pressure and c.level != "fail":
        return Check("disk", "fail", f"the kubelet reports DiskPressure ({c.detail.split(',')[0]}"
                     "): pods are evicted and new ones not scheduled" + prune_hint(engine))
    return c


def runtime_check(engine: ContainerEngine, clusters: int, *, already_running: bool,
                  jenkins: bool) -> Check:
    """`doctor`: the free space where the containers run (the Podman VM on macOS, the host on
    Linux). Before `up` it must also hold the environment (about 1.3 GiB per cluster)."""
    text = engine.host_command(f"df -Pk {' '.join(RUNTIME_PATHS)} 2>/dev/null; true")
    spaces = parse_df(text or "")
    if not spaces:
        return Check("disk (runtime)", "warn", "cannot read the free space where the containers "
                     f"run ({engine.binary} machine not reachable, or Docker Desktop)")
    space = spaces[0]  # the most specific path that exists
    fail_at = JENKINS_OFFLINE_AT if jenkins else FAIL_AT
    breaks = JENKINS_BREAKS if jenkins else FULL_BREAKS
    c = space_check("disk (runtime)", f"{space.path} where the containers run", space,
                    fail_at=fail_at, breaks=breaks, remedy=prune_hint(engine))
    need = clusters * MIB_PER_CLUSTER * MIB
    if already_running or c.level != "ok":
        return c
    if space.free < need + WARN_BELOW:
        return Check("disk (runtime)", "warn", f"{c.detail}; {clusters} cluster(s) take about "
                     f"{human(need)}, which leaves less than {human(WARN_BELOW)}: {breaks}"
                     + prune_hint(engine))
    return Check("disk (runtime)", "ok", f"{c.detail}; {clusters} cluster(s) take about "
                 f"{human(need)}")
