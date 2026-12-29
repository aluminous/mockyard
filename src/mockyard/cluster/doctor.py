"""Pre-flight checks for the machine: runtime, memory, kubectl, inotify, Kind binaries.

Memory budget: about 0.7 GiB per cluster plus a per-component figure. Basis: in the
multi-cluster PoC three idle Kind clusters added about 1.5 GiB to the Podman VM
(docs/poc-findings/multicluster.md). In M1b, three clusters with Istio and Argo Rollouts on the
two targets added about 2.5 GiB right after `up` (0.4 GiB per target for both components).
Jenkins and the emulator pod (later milestones) add their own figures.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from mockyard.cluster import disk
from mockyard.cluster.components import default_registry
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.kind import KindTool
from mockyard.cluster.profiles import Profile, load_profile
from mockyard.cluster.status import Check
from mockyard.cluster.topology import Topology
from mockyard.core.errors import MockyardError
from mockyard.core.runner import CommandRunner

GIB = 1024**3
MIB_PER_CLUSTER = 717  # 0.7 GiB
COMPONENT_MIB = {"istio": 300, "argo-rollouts": 100, "emulators": 700, "jenkins": 2048,
                 "jenkins-agent": 512}
"""Jenkins: its container limit (`jenkins.memory_limit`, default 2 GiB; measured 750 MiB idle,
940 MiB after builds). One hub with the emulators and Jenkins: about 3.4 GiB in all
(docs/jenkins.md)."""
# Kind's recommendation; the PoC ran 3 clusters + Rollouts fine with 76494 watches.
INOTIFY_WATCHES_RECOMMENDED = 524288
INOTIFY_INSTANCES_RECOMMENDED = 512
INOTIFY_WATCHES_MINIMUM = 16384


def memory_budget_mib(clusters: int, components: Sequence[str] = ()) -> int:
    """Budget for `clusters` clusters running `components` (one entry per cluster install)."""
    return clusters * MIB_PER_CLUSTER + sum(COMPONENT_MIB.get(c, 200) for c in components)


def parse_meminfo(text: str) -> dict[str, int]:
    """`/proc/meminfo` as kB values."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0])
    return out


def check_runtime(engine: ContainerEngine) -> Check:
    try:
        v = engine.version()
    except MockyardError as e:
        return Check(
            "runtime", "fail", f"{engine.binary} not reachable: {e.message.splitlines()[0]}"
        )
    if not v["server"]:
        return Check("runtime", "fail", f"{engine.binary} client {v['client']} has no server")
    return Check("runtime", "ok", f"{engine.binary} client {v['client']}, server {v['server']}")


def check_memory(
    engine: ContainerEngine,
    clusters: int,
    already_running: bool,
    components: Sequence[str] = (),
) -> Check:
    need = memory_budget_mib(clusters, components)
    text = engine.host_command("cat /proc/meminfo")
    if text is None:
        return Check("memory", "warn", f"cannot read runtime memory; budget is {need} MiB")
    info = parse_meminfo(text)
    avail = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
    total = info.get("MemTotal", 0) // 1024
    detail = f"{avail} MiB available of {total} MiB; {clusters} clusters need about {need} MiB"
    if already_running:
        return Check("memory", "ok", f"{avail} MiB available of {total} MiB (environment is up)")
    if avail < need:
        return Check("memory", "fail", detail + "; stop other clusters or enlarge the VM")
    if avail < need * 1.5:
        return Check("memory", "warn", detail + "; little headroom left")
    return Check("memory", "ok", detail)


def check_inotify(engine: ContainerEngine) -> Check:
    text = engine.host_command(
        "cat /proc/sys/fs/inotify/max_user_watches /proc/sys/fs/inotify/max_user_instances"
    )
    if text is None or len(text.split()) != 2:
        return Check("inotify", "warn", "cannot read inotify limits of the runtime host")
    watches, instances = (int(x) for x in text.split())
    detail = f"max_user_watches={watches}, max_user_instances={instances}"
    if watches < INOTIFY_WATCHES_MINIMUM:
        return Check(
            "inotify",
            "fail",
            detail + f"; raise max_user_watches (>= {INOTIFY_WATCHES_RECOMMENDED})",
        )
    if watches < INOTIFY_WATCHES_RECOMMENDED or instances < INOTIFY_INSTANCES_RECOMMENDED:
        return Check(
            "inotify",
            "warn",
            detail + f"; Kind recommends {INOTIFY_WATCHES_RECOMMENDED}/"
            f"{INOTIFY_INSTANCES_RECOMMENDED} (3 clusters with Rollouts ran fine at 76494)",
        )
    return Check("inotify", "ok", detail)


def _seen_in_vm(engine: ContainerEngine, folder: Path) -> bool | str:
    """Write a sentinel file into `folder` and read it from inside the Podman VM: True when
    seen, False when not, a message when the file cannot be written."""
    token = uuid.uuid4().hex
    sentinel = folder / f".doctor-{token}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(token)
    except OSError as e:
        return f"cannot write in {folder}: {e}"
    try:
        seen = engine.host_command(f"cat {shlex.quote(str(sentinel.resolve()))}")
    finally:
        sentinel.unlink(missing_ok=True)
    return seen is not None and seen.strip() == token


def check_workspace_shared(engine: ContainerEngine, workspace: Path) -> Check | None:
    """macOS + Podman: the workspace must be in a folder shared into the Podman VM, or the
    hub's `share/` mount is empty. Verified with a sentinel file read from inside the VM."""
    if sys.platform != "darwin" or engine.provider != "podman":
        return None
    seen = _seen_in_vm(engine, workspace / ".mockyard")
    if isinstance(seen, str):
        return Check("workspace-shared", "fail", seen)
    if seen:
        return Check("workspace-shared", "ok", f"{workspace} is visible inside the Podman VM")
    return Check(
        "workspace-shared",
        "fail",
        f"{workspace} is not visible inside the Podman VM, so the hub's share/ mount would be "
        "empty; use a workspace under a shared folder (default: /Users) or add a volume to the "
        "Podman machine",
    )


def check_folder_shared(engine: ContainerEngine, name: str, folder: Path,
                        mount: str) -> Check | None:
    """The same check for a folder mounted from outside the workspace (the fetch cache, the
    mocks folder); a folder that does not exist yet is checked through its nearest parent."""
    if sys.platform != "darwin" or engine.provider != "podman":
        return None
    probe = folder
    while not probe.is_dir() and probe.parent != probe:
        probe = probe.parent
    seen = _seen_in_vm(engine, probe)
    if isinstance(seen, str):
        return Check(name, "fail", seen)
    if seen:
        return Check(name, "ok", f"{folder} is visible inside the Podman VM")
    return Check(name, "fail", f"{folder} is not visible inside the Podman VM, so {mount} would "
                 "be empty; move it under a shared folder (default: /Users) or add a volume to "
                 "the Podman machine")


def outside_folders(topology: Topology | None, workspace: Path) -> list[tuple[str, Path, str]]:
    """Mounted folders that do not lie in the workspace: (check name, folder, what mounts it)."""
    from mockyard.fetch.cache import default_cache_dir

    found = [("cache-shared", default_cache_dir(workspace),
              "the registry proxy's cache mount")]
    if topology is not None and topology.mounts.mocks is not None:
        found.append(("mocks-shared", topology.mounts.mocks, "the hub's mocks mount"))
    ws = workspace.resolve()
    return [(n, f.resolve(), m) for n, f, m in found if not f.resolve().is_relative_to(ws)]


PROXY_VARIABLES = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
                   "all_proxy")


def check_jenkins_plugins(topology: Topology) -> Check | None:
    """The effective Jenkins plugin set and whether the project's lock holds it."""
    from mockyard.cluster.inventory import topology_lock_path
    from mockyard.fetch import jenkins_plugins as jp
    from mockyard.fetch.lock import load_lock, packaged_lock

    spec = topology.jenkins
    if spec is None or not spec.enabled:
        return None
    try:
        add = spec.additions()
    except ValueError as e:
        return Check("jenkins plugins", "fail", str(e))
    packaged = packaged_lock()
    default = len(packaged.files_for(jp.PURPOSE))
    if not add:
        return Check("jenkins plugins", "ok", f"Mockyard's default set ({default} plugins)")
    lock = None
    path = topology_lock_path(topology.source) if topology.source else None
    if path is not None and path.is_file():
        try:
            lock = load_lock(path)
        except MockyardError as e:
            return Check("jenkins plugins", "fail", e.message)
    why = jp.lock_current(lock, jp.load_declared(), add, packaged)
    added = ", ".join(f"{n}{':' + v if v else ''}" for n, v in add.items())
    if why is not None:
        return Check("jenkins plugins", "fail", f"default set + {added}: {why}; run "
                     f"`mockyard lock update -f {topology.source}`")
    assert lock is not None
    return Check("jenkins plugins", "ok", f"default set + {added}: "
                 f"{len(lock.files_for(jp.PURPOSE))} plugins in {path} (default {default})")


def check_loopback_proxy(environ: dict[str, str] | None = None) -> Check | None:
    """Information: a proxy is set and NO_PROXY does not list 127.0.0.1 and localhost. Mockyard
    sends its own loopback calls (port-forwards, the local backend) past the proxy; other
    clients honouring the variables (test code, scripts) would send them to the proxy."""
    env = os.environ if environ is None else environ
    proxies = [k for k in PROXY_VARIABLES if env.get(k)]
    if not proxies:
        return None
    listed = {e.strip().lower() for e in
              (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",")}
    missing = [h for h in ("127.0.0.1", "localhost") if h not in listed]
    if not missing:
        return None
    return Check("loopback-proxy", "ok",
                 f"{', '.join(proxies)} set and NO_PROXY lacks {', '.join(missing)}: Mockyard "
                 "skips the proxy for loopback URLs itself, but other HTTP clients (your test "
                 "code) would send calls to 127.0.0.1 port-forwards to the proxy; add "
                 "127.0.0.1,localhost to NO_PROXY")


KUBECTL_MINIMUM = (1, 26)
"""Host kubectl: a prerequisite, not bundle content. Server-side apply, `--for=jsonpath` waits
and `create --raw -f -` are used; kubectl supports servers one minor version either side, but
1.26+ handled both profiles (Kubernetes 1.21 and 1.31) in practice."""
HELM_MINIMUM = (3, 8)
"""Host Helm (installs the pinned Istio charts from local files): a prerequisite."""


def _version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"v?(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def check_kubectl(runner: CommandRunner) -> Check:
    if runner.which("kubectl") is None:
        return Check("kubectl", "fail", "kubectl not found on PATH (a host prerequisite, not "
                     "part of bundles: install it before going offline)")
    try:
        data = runner.run(["kubectl", "version", "--client", "-o", "json"], timeout=30).json()
    except MockyardError as e:
        return Check("kubectl", "fail", e.message.splitlines()[0])
    version = str((data.get("clientVersion") or {}).get("gitVersion", "?"))
    if _version_tuple(version)[:2] < KUBECTL_MINIMUM:
        return Check("kubectl", "warn", f"{version}; Mockyard is tested with >= "
                     f"{'.'.join(map(str, KUBECTL_MINIMUM))}")
    return Check("kubectl", "ok", version)


def check_helm(runner: CommandRunner) -> Check:
    if runner.which("helm") is None:
        return Check("helm", "fail", "helm not found on PATH (needed for Istio; a host "
                     "prerequisite, not part of bundles)")
    res = runner.run(["helm", "version", "--short"], timeout=30, check=False)
    version = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr) \
        else "?"
    v = _version_tuple(version)
    if not v or v[0] < 3:
        return Check("helm", "fail", f"{version}: Helm 3 or newer is required")
    if v[:2] < HELM_MINIMUM:
        return Check("helm", "warn", f"{version}; Mockyard is tested with >= "
                     f"{'.'.join(map(str, HELM_MINIMUM))}")
    return Check("helm", "ok", version)


def check_kind(
    profiles: Sequence[Profile],
    tools_dir: Path,
    runner: CommandRunner,
) -> list[Check]:
    checks = []
    for pin in {p.kind.version: p.kind for p in profiles}.values():
        tool = KindTool(pin, tools_dir, runner)
        name = f"kind {pin.version}"
        try:
            state = tool.verify()
        except MockyardError as e:
            checks.append(Check(name, "fail", e.message))
            continue
        if state == "ok":
            checks.append(Check(name, "ok", f"{tool.path} (sha256 verified)"))
        elif state == "missing":
            checks.append(Check(name, "warn", f"{tool.path} missing; `mockyard up` downloads it"))
        else:
            checks.append(Check(name, "fail", f"{tool.path} does not match the pinned sha256"))
    return checks


def check_local_images(engine: ContainerEngine, topology: Topology) -> list[Check]:
    """With local images declared: the runtime API socket the registry proxy mounts, and each
    local image in the runtime's store."""
    local = topology.local_images
    if not local:
        return []
    out = []
    sock = engine.runtime_socket()
    if engine.provider == "podman":
        res = engine.runner.run(["podman", "info", "--format", "json"], check=False, timeout=30)
        try:
            exists = bool(((res.json().get("host") or {}).get("remoteSocket") or {})
                          .get("exists")) if res.ok else False
        except Exception:  # noqa: BLE001 - CommandError or ValueError on bad output
            exists = False
        out.append(Check("runtime-socket", "ok" if exists else "fail",
                         f"{sock} (mounted into the registry proxy for local images)"
                         if exists else f"the Podman API socket {sock} does not exist; local "
                         "images need it (rootful Podman machine: `podman machine inspect`)"))
    else:
        out.append(Check("runtime-socket", "warn", f"{sock} assumed (Docker is supported by "
                         "analogy, not tested)"))
    for img in local:
        if engine.image_exists(img.source):
            out.append(Check(f"local image {img.source}", "ok",
                             f"in the {engine.provider} store; served as {img.ref}"))
        else:
            out.append(Check(f"local image {img.source}", "fail",
                             f"not in the {engine.provider} image store: build it with "
                             f"`{engine.provider} build -t {img.source} <context>`"))
    return out


def run_doctor(
    topology: Topology | None,
    *,
    workspace: Path,
    runner: CommandRunner,
    already_running: bool = False,
    offline: bool | None = None,
    export_ca: Path | None = None,
    network: bool = True,
) -> list[Check]:
    """All checks. Without a topology, assume three clusters on the `modern` profile.

    Besides the machine checks: the fetch side (curl and its trust source, TLS interception
    with the issuer, the corporate CA exported when interception is detected, the hosts the
    topology's artifacts come from) and, offline, whether the cache satisfies the lock."""
    provider = topology.runtime.provider if topology else "podman"
    engine = ContainerEngine(provider, runner)
    if topology is not None:
        profiles = [load_profile(c.profile, topology.base_dir) for c in topology.clusters.values()]
        clusters = len(topology.clusters)
        registry = default_registry()
        components = [
            c.name
            for spec in topology.clusters.values()
            for c in registry.resolve(spec.roles, spec.components)
        ]
        # The top-level sections add their hub components (as Environment does).
        for name, spec_ in (("emulators", topology.emulators), ("jenkins", topology.jenkins)):
            if spec_ is not None and spec_.enabled and name not in components:
                components.append(name)
        if topology.jenkins is not None and topology.jenkins.enabled:  # one per agent pod
            components += ["jenkins-agent"] * sum(a.replicas for a in topology.jenkins.agents)
    else:
        profiles, clusters = [load_profile("modern", workspace)], 3
        components = ["istio", "argo-rollouts"] * 2
    from mockyard.fetch.cache import default_cache_dir

    runtime = check_runtime(engine)
    checks = [runtime]
    checks += disk.host_checks([("the workspace's .mockyard", workspace / ".mockyard"),
                                ("the fetch cache", default_cache_dir(workspace))])
    if runtime.ok:
        checks += [
            check_memory(engine, clusters, already_running, components),
            disk.runtime_check(engine, clusters, already_running=already_running,
                               jenkins="jenkins" in components),
            check_inotify(engine),
        ]
        shared = check_workspace_shared(engine, workspace)
        if shared is not None:
            checks.append(shared)
        for name, folder, mount in outside_folders(topology, workspace):
            if (other := check_folder_shared(engine, name, folder, mount)) is not None:
                checks.append(other)
        if topology is not None:
            checks += check_local_images(engine, topology)
    if topology is not None and (jc := check_jenkins_plugins(topology)) is not None:
        checks.append(jc)
    if (proxy := check_loopback_proxy()) is not None:
        checks.append(proxy)
    checks.append(check_kubectl(runner))
    checks.append(check_helm(runner))
    checks += check_kind(profiles, workspace / ".tools", runner)
    checks += fetch_checks(topology, workspace=workspace, runner=runner, offline=offline,
                           export_ca=export_ca, network=network)
    return checks


def fetch_checks(
    topology: Topology | None,
    *,
    workspace: Path,
    runner: CommandRunner,
    offline: bool | None = None,
    export_ca: Path | None = None,
    network: bool = True,
) -> list[Check]:
    from mockyard.fetch import doctor as fd
    from mockyard.fetch.cli import host_platform
    from mockyard.fetch.curl import Curl
    from mockyard.fetch.fetcher import offline_from_env

    offline = offline_from_env() if offline is None else offline
    out: list[Check] = []

    def add(c: fd.Check) -> None:
        out.append(Check(c.name, c.level, c.detail))

    curl = Curl()
    add(fd.check_curl(curl))
    if offline or not network:
        out.append(Check("tls", "ok", "skipped (offline)" if offline else "skipped"))
    else:
        tls, report = fd.check_tls(curl)
        add(tls)
        if report is not None and report.intercepted:
            dest = export_ca or workspace / ".tools" / "corp-ca.pem"
            try:
                res = fd.export_private_cas(dest, runner=runner)
                level: fd.Level = "ok" if res["verifies"] else "warn"
                verdict = "verifies" if res["verifies"] else "does NOT verify"
                out.append(Check("ca-export", level,
                                 f"corporate CA exported to {res['path']} ({res['count']} "
                                 f"certificate(s); {verdict} {fd.PROBE_HOST}); hand it to "
                                 "tools that do not read the OS trust store"))
            except MockyardError as e:
                out.append(Check("ca-export", "fail", f"{e.message} ({e.hint or ''})"))
    if topology is None:
        return out
    from mockyard.cluster.environment import Environment
    from mockyard.cluster.inventory import resolve_with_lock

    try:
        env = Environment(topology, workspace=workspace, runner=runner, offline=offline)
        inv = env.inventory(platforms=[host_platform()])
        needed = resolve_with_lock(inv.lock, env.lock)
    except MockyardError as e:
        out.append(Check("inventory", "fail", e.message))
        return out
    counts = ", ".join(f"{v} {k}" for k, v in sorted(inv.counts().items()))
    lock_state = f"lock {env.lock_path}" if env.lock is not None else (
        f"no lock yet ({env.lock_path}; `mockyard lock update -f {topology.source}`)")
    out.append(Check("inventory", "ok", f"{counts}; {lock_state}"))
    if offline:
        from mockyard.cluster.inventory import missing_from_cache

        missing = missing_from_cache(needed, env.fetcher.cache, platforms=inv.platforms,
                                     hosts=inv.hosts)
        if missing:
            out.append(Check("offline-cache", "fail",
                             f"{len(missing)} artifact(s) missing from {env.cache_dir}: "
                             + "; ".join(str(m) for m in missing[:5])))
        else:
            out.append(Check("offline-cache", "ok", f"the cache {env.cache_dir} holds every "
                             "artifact the topology needs"))
        out.append(Check("hosts", "ok", "hosts the artifacts come from (for an allowlist "
                         "request): " + ", ".join(static_hosts(needed, env))))
        return out
    if not network:
        out.append(Check("hosts", "ok", "hosts (without redirect discovery): "
                         + ", ".join(static_hosts(needed, env))))
        return out
    add(fd.check_reachability(needed, env.client, inv.platforms[0]))
    return out


KNOWN_REDIRECTS = {
    "registry-1.docker.io": ["auth.docker.io", "production.cloudfront.docker.com"],
    "quay.io": ["cdn01.quay.io"],
    "ghcr.io": ["pkg-containers.githubusercontent.com"],
    "github.com": ["release-assets.githubusercontent.com"],
    "blob.istio.io": ["istio-release.r2.istio.io"],
}


def static_hosts(lock: object, env: object) -> list[str]:
    """Registry and file hosts of a lock plus their known redirect targets (no network)."""
    from urllib.parse import urlsplit

    from mockyard.fetch.lock import Lock
    from mockyard.fetch.oci import parse_reference

    assert isinstance(lock, Lock)
    hosts: list[str] = []
    client = env.client
    for img in lock.images:
        hosts.append(client.endpoint_host(parse_reference(img.ref)))
    hosts += [urlsplit(f.url).hostname or "?" for f in lock.files]
    from mockyard.fetch.doctor import git_source_host

    hosts += [h for g in lock.git if (h := git_source_host(g.source))]
    for h in list(hosts):
        hosts += KNOWN_REDIRECTS.get(h, [])
    return sorted(dict.fromkeys(hosts))
