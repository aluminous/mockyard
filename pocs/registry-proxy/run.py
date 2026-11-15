"""Registry-proxy PoC: nodes pull every image through a read-only proxy on the runtime network.

    uv run pocs/registry-proxy/run.py [--profile modern|legacy|both] [--measure] [--keep]

Essential checks (default: both profiles, one cluster at a time, about 2.5 minutes):
  - mirror configuration per node generation (modern: `_default` hosts.toml via an extraMount, no
    patch, no restart; legacy: config_path patch + per-registry hosts.toml),
  - pulls by tag / digest / short name / localhost / production registry name,
  - undeclared images: 404, recorded, no fallback to the real registry, pod identified,
  - the local image loop (Always + rollout restart, digest pin, IfNotPresent + moving tag,
    production name direct and mapped),
  - the proxy's only outbound connection is the Podman socket.
--measure (modern only, adds about 1.5 minutes): side-load (`kind load` + layer prune) versus lazy
pulls through the proxy for the reference-single images (time, disk), largest-image throughput,
host-process proxy versus container proxy, export cost of a ~300 MB local image.

Everything it creates is prefixed `my-poc-reg-` (clusters, proxy container, network) or labelled
`mockyard-poc=registry-proxy` (images) and is removed on exit, also on failure.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "out"
CACHE = ROOT / ".tools" / "cache"
NET = "my-poc-reg-net"
PROXY = "my-poc-reg-proxy"
PROXY_URL = f"http://{PROXY}:5000"
LABEL = "mockyard-poc=registry-proxy"
LOCK = ROOT / "examples" / "reference" / "mockyard-single.lock.yaml"
EMULATORS = "localhost/mockyard/emulators:0.0.1-a958823e981f"  # tag `up` used last (timings)
PROFILES = {
    "modern": {"kind": ROOT / ".tools/bin/kind-v0.31.0",
               "image": "localhost/mockyard/kindest-node:v1.31.14"},
    "legacy": {"kind": ROOT / ".tools/bin/kind-v0.17.0",
               "image": "localhost/mockyard/kindest-node:v1.21.14"},
}
# containerd 1.6 has no `_default`: one directory per registry host. Hosts not listed here go
# straight to the real registry on legacy nodes (see findings).
LEGACY_HOSTS = ["docker.io", "quay.io", "ghcr.io", "gcr.io", "registry.k8s.io", "k8s.gcr.io",
                "localhost", "registry.corp.example"]
ENV = {**os.environ, "KIND_EXPERIMENTAL_PROVIDER": "podman",
       "KIND_EXPERIMENTAL_PODMAN_NETWORK": NET}

results: list[tuple[str, bool, str]] = []
numbers: dict = {}
created_clusters: list[tuple[str, Path]] = []
proxies: list[subprocess.Popen] = []
KEEP = False


# -- helpers -----------------------------------------------------------------------------------
def sh(cmd, check=True, timeout=600, input=None, env=None) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input,
                       env=env or ENV)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd!r} failed ({r.returncode}): {r.stderr[-1500:]}")
    return r


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail else ""), flush=True)
    return ok


def info(name: str, detail) -> None:
    print(f"INFO  {name}: {detail}", flush=True)


def timed(fn, *a, **kw):
    t = time.monotonic()
    r = fn(*a, **kw)
    return r, round(time.monotonic() - t, 2)


def node_exec(node: str, script: str, check_=True, timeout=600):
    return sh(["podman", "exec", node, "sh", "-c", script], check=check_, timeout=timeout)


def podman_alive() -> bool:
    try:
        return sh(["podman", "info", "--format", "{{.Host.Arch}}"], check=False,
                  timeout=30).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def requests_log() -> list[dict]:
    p = OUT / "requests.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def write_config(**over) -> None:
    lock = yaml.safe_load(LOCK.read_text())
    cached = {i["ref"]: i["digest"] for i in lock["images"]}
    refs = json.loads((CACHE / "index.json").read_text())["refs"]
    cached[EMULATORS] = refs[EMULATORS]
    path = OUT / "config.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    conf = {"cache": "/cache", "store": "/store", "log": "/out/requests.jsonl",
            "podman_socket": "/run/podman/podman.sock", "cached": cached,
            "local": {"localhost/poc-app:dev": "localhost/poc-app:dev"},
            "node_names": old.get("node_names", {})}
    conf.update(over)
    path.write_text(json.dumps(conf, indent=1))
    time.sleep(0.05)


def update_config(fn) -> None:
    path = OUT / "config.json"
    conf = json.loads(path.read_text())
    fn(conf)
    path.write_text(json.dumps(conf, indent=1))
    time.sleep(1.1)  # mtime granularity: make sure the proxy sees a new mtime


def build(tag: str, version: str, extra: str = "",
          base: str = "docker.io/library/alpine:3") -> tuple[str, float]:
    ctx = OUT / "app-ctx"
    shutil.rmtree(ctx, ignore_errors=True)
    ctx.mkdir(parents=True)
    (ctx / "version").write_text(version + "\n")
    (ctx / "Dockerfile").write_text(
        f"FROM {base}\n"
        f"LABEL {LABEL}\n"
        f"{extra}"
        "COPY version /version\n"
        'CMD ["sh", "-c", "cat /version; exec sleep 3600"]\n')
    t = time.monotonic()
    sh(["podman", "build", "--pull=never", "--layers=false", "-q", "-t", tag, str(ctx)])
    dt = round(time.monotonic() - t, 2)
    iid = sh(["podman", "image", "inspect", tag, "--format", "{{.Id}}"]).stdout.strip()
    return iid, dt


# -- proxy -------------------------------------------------------------------------------------
def start_proxy() -> None:
    (OUT / "store").mkdir(parents=True, exist_ok=True)
    sh(["podman", "run", "-d", "--name", PROXY, "--pull=never", "--network", NET,
        "--security-opt", "label=disable",
        "-v", f"{HERE}:/poc:ro", "-v", f"{CACHE}:/cache:ro", "-v", f"{OUT}:/out",
        "-v", f"{OUT / 'store'}:/store",
        "-v", "/run/podman/podman.sock:/run/podman/podman.sock",
        "docker.io/library/python:3.12-slim-bookworm", "python", "-u", "/poc/proxy.py",
        "/out/config.json"])
    for _ in range(50):
        r = sh(["podman", "logs", PROXY], check=False)
        if '"event": "start"' in r.stdout:
            return
        time.sleep(0.2)
    raise RuntimeError("proxy did not start: " + r.stdout + r.stderr)


# -- clusters ----------------------------------------------------------------------------------
def certs_dir(profile: str) -> Path:
    d = OUT / f"certs.d-{profile}"
    shutil.rmtree(d, ignore_errors=True)
    hosts = ["_default"] if profile == "modern" else LEGACY_HOSTS
    for h in hosts:
        (d / h).mkdir(parents=True)
        # `server` = the proxy too: without it a 404 falls back to the real registry. The host
        # tree is required by containerd 1.6 ("invalid `host` tree" otherwise, then upstream).
        (d / h / "hosts.toml").write_text(
            f'server = "{PROXY_URL}"\n'
            f'[host."{PROXY_URL}"]\n  capabilities = ["pull", "resolve"]\n')
    return d


def create_cluster(profile: str) -> tuple[str, str, Path]:
    name = f"my-poc-reg-{profile[0]}"
    p = PROFILES[profile]
    conf: dict = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
                  "nodes": [{"role": "control-plane", "image": p["image"],
                             "extraMounts": [{"hostPath": str(certs_dir(profile)),
                                              "containerPath": "/etc/containerd/certs.d",
                                              "readOnly": True}]}]}
    if profile == "legacy":
        # 1.6 rejects config_path next to the node image's `registry.mirrors` (k8s.gcr.io):
        # remove the mirrors with a JSON patch, set config_path with a merge patch.
        conf["containerdConfigPatches"] = [
            '[plugins."io.containerd.grpc.v1.cri".registry]\n'
            '  config_path = "/etc/containerd/certs.d"\n']
        conf["containerdConfigPatchesJSON6902"] = [
            '[{"op": "remove", "path": "/plugins/io.containerd.grpc.v1.cri/registry/mirrors"}]']
    cfg = OUT / f"kind-{profile}.yaml"
    cfg.write_text(yaml.safe_dump(conf))
    kc = OUT / f"kc-{profile}.yaml"
    created_clusters.append((name, p["kind"]))
    _, dt = timed(sh, [str(p["kind"]), "create", "cluster", "--name", name, "--config", str(cfg),
                       "--kubeconfig", str(kc), "--wait", "240s"], timeout=600)
    node = f"{name}-control-plane"
    numbers.setdefault(profile, {})["kind_create_s"] = dt
    ip = sh(["podman", "inspect", node, "--format",
             f'{{{{(index .NetworkSettings.Networks "{NET}").IPAddress}}}}']).stdout.strip()
    update_config(lambda c: c["node_names"].update({ip: node}))
    return name, node, kc


def delete_cluster(name: str, kind: Path) -> None:
    sh([str(kind), "delete", "cluster", "--name", name], check=False, timeout=300)
    # fallback: Kind under Podman 5.8 cannot list clusters; find nodes by label
    left = sh(["podman", "ps", "-aq", "--filter", f"label=io.x-k8s.kind.cluster={name}"],
              check=False).stdout.split()
    if left:
        sh(["podman", "rm", "-f", "-v", *left], check=False)


def kubectl(kc: Path, *args, check_=True, input=None, timeout=300):
    return sh(["kubectl", "--kubeconfig", str(kc), *args], check=check_, input=input,
              timeout=timeout)


def crictl_pull(node: str, ref: str) -> tuple[bool, float, str]:
    t = time.monotonic()
    r = node_exec(node, f"crictl pull {ref} 2>&1", check_=False)
    return r.returncode == 0, round(time.monotonic() - t, 2), r.stdout.strip().splitlines()[-1]


def journal_hosts(node: str, since: str) -> str:
    return node_exec(node, f"journalctl -u containerd --since '{since}' --no-pager | "
                     "grep -o 'host=[^ ]*' | sort | uniq -c", check_=False).stdout.strip()


def node_now(node: str) -> str:
    return node_exec(node, "date -u '+%Y-%m-%d %H:%M:%S'").stdout.strip()


def deployment(name: str, image: str, policy: str) -> str:
    return yaml.safe_dump({
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": name, "namespace": "default"},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                 "template": {"metadata": {"labels": {"app": name}},
                              "spec": {"terminationGracePeriodSeconds": 0,
                                       "containers": [{"name": "app", "image": image,
                                                       "imagePullPolicy": policy}]}}}})


def running_version(kc: Path, name: str) -> str:
    for _ in range(60):
        pods = json.loads(kubectl(kc, "get", "pods", "-l", f"app={name}", "-o", "json").stdout)
        live = [p["metadata"]["name"] for p in pods["items"]
                if not p["metadata"].get("deletionTimestamp")
                and p["status"].get("phase") == "Running"]
        if len(live) == 1:
            return kubectl(kc, "exec", live[0], "--", "cat", "/version").stdout.strip()
        time.sleep(0.5)
    raise RuntimeError(f"no single running pod for {name}")


def rollout(kc: Path, name: str, restart: bool = True) -> float:
    t = time.monotonic()
    if restart:
        kubectl(kc, "rollout", "restart", f"deploy/{name}")
    kubectl(kc, "rollout", "status", f"deploy/{name}", "--timeout=120s")
    return round(time.monotonic() - t, 2)


def manifest_digest(node: str, repo: str, tag: str, ns: str) -> str:
    out = node_exec(node, f"curl -sI '{PROXY_URL}/v2/{repo}/manifests/{tag}?ns={ns}'").stdout
    for line in out.splitlines():
        if line.lower().startswith("docker-content-digest:"):
            return line.split(":", 1)[1].strip()
    raise RuntimeError("no digest: " + out)


# -- essential checks --------------------------------------------------------------------------
def reference_matrix(profile: str, node: str) -> None:
    lock = yaml.safe_load(LOCK.read_text())
    py = next(i for i in lock["images"] if i["ref"] == "docker.io/library/python:3.12-alpine")
    plat = py["platforms"]["linux/arm64"]
    cases = [
        ("short docker.io name by tag", "python:3.12-alpine", True),
        ("full name by index digest", f"docker.io/library/python@{py['digest']}", True),
        ("full name by platform-manifest digest", f"docker.io/library/python@{plat}", True),
        ("quay.io by tag", "quay.io/argoproj/argo-rollouts:v1.8.3", True),
        ("localhost/ derived image (fetch cache)", EMULATORS, True),
        ("localhost/ local build (Podman store)", "localhost/poc-app:dev", True),
        ("undeclared tag on docker.io", "docker.io/library/busybox:1.36", False),
        ("undeclared digest of a declared repo",
         "docker.io/library/python@sha256:" + "0" * 64, False),
        ("undeclared production registry", "registry.corp.example/team/other:9.9.9", False),
    ]
    since = node_now(node)
    for label, ref, want in cases:
        ok, dt, last = crictl_pull(node, ref)
        check(f"[{profile}] {label}: {'pulled' if want else 'refused'}", ok == want,
              f"{ref} in {dt}s" + ("" if ok else f" ({last[-110:]})"))
        if not want:
            numbers.setdefault(profile, {}).setdefault("refusal_s", {})[ref] = dt
    hosts = journal_hosts(node, since)
    check(f"[{profile}] containerd talked to the proxy only (no fallback to a real registry)",
          hosts and all(PROXY in line for line in hosts.splitlines()), hosts.replace("\n", "; "))
    undeclared = [e for e in requests_log() if e.get("undeclared")]
    seen = {e["image"] for e in undeclared if e["node"] == node}
    check(f"[{profile}] undeclared requests recorded with node and image",
          {"docker.io/library/busybox:1.36", "registry.corp.example/team/other:9.9.9"} <= seen,
          f"{len(undeclared)} lines, e.g. {json.dumps(undeclared[-1])[:220]}")


def legacy_unlisted_host(node: str) -> None:
    """A registry host with no hosts.toml directory goes to the real registry on 1.6."""
    since = node_now(node)
    ref = "public.ecr.aws/mockyard-poc/does-not-exist:0"
    ok, dt, last = crictl_pull(node, ref)
    hosts = journal_hosts(node, since)
    info("[legacy] unlisted registry host (nonexistent ref, a 404 at most)",
         f"pull ok={ok} in {dt}s; containerd hosts: {hosts.replace(chr(10), '; ')}")
    numbers.setdefault("legacy", {})["unlisted_host_goes_upstream"] = "public.ecr.aws" in hosts


def undeclared_pod(profile: str, kc: Path, node: str) -> None:
    t0 = time.monotonic()
    kubectl(kc, "apply", "-f", "-", input=deployment("undeclared", "docker.io/library/nginx:1.27",
                                                       "IfNotPresent"))
    reason = ""
    for _ in range(120):
        pods = json.loads(kubectl(kc, "get", "pods", "-l", "app=undeclared", "-o", "json").stdout)
        st = [cs for p in pods["items"] for cs in p["status"].get("containerStatuses", [])]
        reason = st[0]["state"].get("waiting", {}).get("reason", "") if st else ""
        if reason in ("ErrImagePull", "ImagePullBackOff"):
            break
        time.sleep(0.25)
    dt = round(time.monotonic() - t0, 2)
    ev = json.loads(kubectl(kc, "get", "events", "--field-selector", "reason=Failed",
                            "-o", "json").stdout)["items"]
    failed = [e for e in ev if "nginx:1.27" in e.get("message", "")]
    pod = failed[0]["involvedObject"]["name"] if failed else "?"
    rec = [e for e in requests_log() if e.get("image") == "docker.io/library/nginx:1.27"]
    check(f"[{profile}] pod with an undeclared image fails fast", reason in ("ErrImagePull",
          "ImagePullBackOff") and dt < 20, f"{reason} after {dt}s")
    check(f"[{profile}] proxy record + kubelet event identify the pod", bool(rec and failed),
          f'pod default/{pod} asked for image docker.io/library/nginx:1.27, which is not declared '
          f'(proxy: node {rec[-1]["node"] if rec else "?"}; event: '
          f'{failed[0]["message"][:90] if failed else "-"})')
    numbers.setdefault(profile, {})["undeclared_pod_fail_s"] = dt
    kubectl(kc, "delete", "deploy", "undeclared", "--wait=false")


def local_loop(profile: str, kc: Path, node: str) -> None:
    n = numbers.setdefault(profile, {}).setdefault("local_loop", {})
    _, n["build_v1_s"] = build("localhost/poc-app:dev", "v1")
    kubectl(kc, "apply", "-f", "-", input=deployment("app-always", "localhost/poc-app:dev",
                                                       "Always"))
    n["first_deploy_s"] = rollout(kc, "app-always", restart=False)
    check(f"[{profile}] local image deployed (Always)", running_version(kc, "app-always") == "v1")
    iid2, n["rebuild_v2_s"] = build("localhost/poc-app:dev", "v2")
    n["rollout_restart_v2_s"] = rollout(kc, "app-always")
    check(f"[{profile}] rebuild + rollout restart runs the new build (Always)",
          running_version(kc, "app-always") == "v2",
          f"build {n['rebuild_v2_s']}s, rollout restart -> Ready {n['rollout_restart_v2_s']}s")
    n["rollout_restart_unchanged_s"] = rollout(kc, "app-always")
    last = [e for e in requests_log() if e.get("local") == "localhost/poc-app:dev"][-1]
    info(f"[{profile}] restart with an unchanged image",
         f"{n['rollout_restart_unchanged_s']}s; proxy exported={last.get('exported')} "
         f"inspect={last.get('inspect_s')}s")

    # digest pin: no reliance on pull policy
    _, n["rebuild_v3_s"] = build("localhost/poc-app:dev", "v3")
    t = time.monotonic()
    d = manifest_digest(node, "poc-app", "dev", "localhost")
    n["digest_lookup_s"] = round(time.monotonic() - t, 2)
    kubectl(kc, "apply", "-f", "-", input=deployment("app-digest", "localhost/poc-app:dev",
                                                       "IfNotPresent"))
    rollout(kc, "app-digest", restart=False)
    t = time.monotonic()
    kubectl(kc, "set", "image", "deploy/app-digest", f"app=localhost/poc-app@{d}")
    rollout(kc, "app-digest", restart=False)
    n["digest_rollout_s"] = round(time.monotonic() - t, 2)
    check(f"[{profile}] set image name@<manifest digest> rolls out the new build",
          running_version(kc, "app-digest") == "v3", f"{d[:19]}..., {n['digest_rollout_s']}s")

    # IfNotPresent + moving tag: the node keeps what it has
    kubectl(kc, "apply", "-f", "-", input=deployment("app-ifnp", "localhost/poc-app:dev",
                                                       "IfNotPresent"))
    rollout(kc, "app-ifnp", restart=False)
    before = running_version(kc, "app-ifnp")
    build("localhost/poc-app:dev", "v4")
    rollout(kc, "app-ifnp")
    after = running_version(kc, "app-ifnp")
    check(f"[{profile}] IfNotPresent + moving tag keeps the old build after restart",
          after == before, f"before {before}, after rebuild+restart {after}")

    # production registry name, (a) built with that name, (b) mapped from another local name
    prod = "registry.corp.example/team/app:1.2.3"
    update_config(lambda c: c["local"].update({prod: prod}))
    build(prod, "prod-direct")
    kubectl(kc, "apply", "-f", "-", input=deployment("app-prod", prod, "Always"))
    rollout(kc, "app-prod", restart=False)
    check(f"[{profile}] production name, local build tagged with it",
          running_version(kc, "app-prod") == "prod-direct")
    update_config(lambda c: c["local"].update({prod: "localhost/poc-app:dev"}))
    build("localhost/poc-app:dev", "prod-mapped")
    rollout(kc, "app-prod")
    check(f"[{profile}] production name mapped to localhost/poc-app:dev",
          running_version(kc, "app-prod") == "prod-mapped")
    for dname in ("app-always", "app-digest", "app-ifnp", "app-prod"):
        kubectl(kc, "delete", "deploy", dname, "--wait=false")
    ev = json.loads(kubectl(kc, "get", "events", "-A", "--field-selector", "reason=Pulling",
                            "-o", "json").stdout)["items"]
    info(f"[{profile}] Pulling events now", f"{len(ev)} (the current `image-pulls` check would "
         "flag every one)")


def hermetic() -> None:
    out = [e for e in requests_log() if e.get("event") == "outbound-connect"]
    addrs = sorted({e["address"] for e in out})
    check("proxy made no network connection (only the Podman socket)",
          addrs == ["/run/podman/podman.sock"], f"{len(out)} connects to {addrs}")


# -- measurements ------------------------------------------------------------------------------
REF_IMAGES = ["docker.io/library/python:3.12-alpine", "docker.io/istio/pilot:1.25.5",
              "docker.io/istio/proxyv2:1.25.5", "quay.io/argoproj/argo-rollouts:v1.8.3",
              EMULATORS]


def node_disk(node: str) -> dict:
    out = node_exec(node, "du -sxm /var/lib/containerd/io.containerd.content.v1.content "
                    "/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs "
                    "/var/lib/containerd").stdout.split()
    return {"content_mb": int(out[0]), "snapshots_mb": int(out[2]), "total_mb": int(out[4])}


def archives() -> list[Path]:
    code = ("import json,sys\n"
            "from mockyard.fetch.cache import Cache\n"
            "from mockyard.fetch.sources import CurlOciImageSource\n"
            "s=CurlOciImageSource(cache=Cache(sys.argv[1]), offline=True)\n"
            "print(json.dumps([str(s.fetch(r, platform='linux/arm64').path) "
            "for r in sys.argv[2:]]))\n")
    out = sh(["uv", "run", "--project", str(ROOT), "python", "-c", code, str(CACHE),
              *REF_IMAGES], env={**ENV, "MOCKYARD_OFFLINE": "1"}).stdout
    return [Path(p) for p in json.loads(out.strip().splitlines()[-1])]


def measure(kc_unused, node: str, name: str, kind: Path) -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from mockyard.cluster.images import layer_blobs

    m = numbers.setdefault("measure", {})
    m["disk_empty"] = node_disk(node)
    # 1. side-load the way `up` does: kind load image-archive + prune of layer blobs
    paths = archives()
    t0 = time.monotonic()
    loads = {}
    for ref, p in zip(REF_IMAGES, paths, strict=False):
        _, loads[ref] = timed(sh, [str(kind), "load", "image-archive", str(p), "--name", name])
        blobs = layer_blobs(node_exec(node, "ctr -n k8s.io content ls").stdout)
        if blobs:
            node_exec(node, "ctr -n k8s.io content rm " + " ".join(blobs))
    m["sideload_total_s"] = round(time.monotonic() - t0, 2)
    m["sideload_each_s"] = loads
    m["sideload_bytes"] = {r: p.stat().st_size for r, p in zip(REF_IMAGES, paths, strict=False)}
    m["disk_sideloaded"] = node_disk(node)
    for ref in REF_IMAGES:
        node_exec(node, f"crictl rmi {ref}", check_=False)
    m["disk_after_rmi"] = node_disk(node)
    # 2. lazy pulls through the proxy, serial (kubelet's default serializeImagePulls) ...
    t0 = time.monotonic()
    pulls = {}
    for ref in REF_IMAGES:
        ok, dt, _ = crictl_pull(node, ref)
        pulls[ref] = dt if ok else None
    m["proxy_serial_total_s"] = round(time.monotonic() - t0, 2)
    m["proxy_serial_each_s"] = pulls
    m["disk_proxy_pulled"] = node_disk(node)
    for ref in REF_IMAGES:
        node_exec(node, f"crictl rmi {ref}", check_=False)
    # ... and parallel
    t0 = time.monotonic()
    node_exec(node, " & ".join(f"crictl pull {r} >/dev/null" for r in REF_IMAGES) + " & wait")
    m["proxy_parallel_wall_s"] = round(time.monotonic() - t0, 2)
    check("[measure] side-load vs proxy measured", all(v is not None for v in pulls.values()),
          f"side-load {m['sideload_total_s']}s, proxy serial {m['proxy_serial_total_s']}s, "
          f"parallel {m['proxy_parallel_wall_s']}s")

    # 3. raw throughput of the largest blob: container proxy vs a host process
    lock = yaml.safe_load(LOCK.read_text())
    pv = next(i for i in lock["images"] if i["ref"] == "docker.io/istio/proxyv2:1.25.5")
    man = json.loads((CACHE / "blobs/sha256" / pv["platforms"]["linux/arm64"][7:]).read_bytes())
    big = max(man["layers"], key=lambda x: x["size"])
    url = f"/v2/istio/proxyv2/blobs/{big['digest']}?ns=docker.io"
    fmt = "%{size_download} %{time_total}"
    r = node_exec(node, f"for i in 1 2 3; do curl -s -o /dev/null -w '{fmt}\\n' "
                  f"'{PROXY_URL}{url}'; done").stdout.split("\n")
    m["blob_container_proxy"] = [ln for ln in r if ln]
    host_conf = json.loads((OUT / "config.json").read_text())
    sock = sh(["podman", "machine", "inspect", "--format",
               "{{.ConnectionInfo.PodmanSocket.Path}}"]).stdout.strip()
    host_conf.update({"cache": str(CACHE), "store": str(OUT / "store-host"),
                      "log": str(OUT / "requests-host.jsonl"), "podman_socket": sock,
                      "port": 5001, "bind": "127.0.0.1"})
    (OUT / "config-host.json").write_text(json.dumps(host_conf))
    hp = subprocess.Popen([sys.executable, str(HERE / "proxy.py"), str(OUT / "config-host.json")],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proxies.append(hp)
    time.sleep(1.5)
    r = node_exec(node, "for i in 1 2 3; do curl -s -o /dev/null -w "
                  f"'{fmt}\\n' 'http://host.containers.internal:5001{url}'; done",
                  check_=False).stdout.split("\n")
    m["blob_host_proxy"] = [ln for ln in r if ln]
    m["largest_blob"] = {"digest": big["digest"], "bytes": big["size"]}
    # full pull of the largest image from the host process
    certs = OUT / "certs.d-modern" / "_default" / "hosts.toml"
    saved = certs.read_text()
    certs.write_text(saved.replace(PROXY_URL, "http://host.containers.internal:5001"))
    node_exec(node, "crictl rmi docker.io/istio/proxyv2:1.25.5", check_=False)
    ok, m["proxyv2_pull_host_proxy_s"], _ = crictl_pull(node, "docker.io/istio/proxyv2:1.25.5")
    certs.write_text(saved)
    node_exec(node, "crictl rmi docker.io/istio/proxyv2:1.25.5", check_=False)
    ok2, m["proxyv2_pull_container_proxy_s"], _ = crictl_pull(node,
                                                             "docker.io/istio/proxyv2:1.25.5")
    hp.terminate()
    info("[measure] largest image via host process / container",
         f"{m['proxyv2_pull_host_proxy_s']}s ({ok}) / {m['proxyv2_pull_container_proxy_s']}s")

    # 4. export cost of a realistic local image (~300 MB, incompressible)
    big_tag = "localhost/poc-big:dev"
    update_config(lambda c: c["local"].update({big_tag: big_tag}))
    _, m["big_build_s"] = build(big_tag, "big1",
                                extra="RUN head -c 300000000 /dev/urandom > /big.bin\n")
    ok, m["big_first_pull_s"], _ = crictl_pull(node, big_tag)
    ex = [e for e in requests_log() if e.get("event") == "local-export"][-1]
    m["big_export"] = {k: ex.get(k) for k in ("export_s", "bytes", "inspect_s")}
    ok2, m["big_second_pull_s"], _ = crictl_pull(node, big_tag)
    t0 = time.monotonic()
    sh(["podman", "save", "--format", "docker-archive", "-o", str(OUT / "big-save.tar"), big_tag])
    m["big_host_side_podman_save_s"] = round(time.monotonic() - t0, 2)
    (OUT / "big-save.tar").unlink(missing_ok=True)
    # change only a small top layer on top of the 300 MB one: podman's export has no per-layer
    # mode, so the proxy still streams (and hashes) the whole image once per new image ID
    build(big_tag, "big2", base=big_tag)
    ok3, m["big_small_change_pull_s"], _ = crictl_pull(node, big_tag)
    ex = [e for e in requests_log() if e.get("event") == "local-export"][-1]
    m["big_small_change_export"] = {k: ex.get(k) for k in ("export_s", "bytes")}
    check("[measure] large local image pulled through the proxy", ok and ok2,
          f"first {m['big_first_pull_s']}s (export {m['big_export']}), "
          f"unchanged {m['big_second_pull_s']}s, host `podman save` "
          f"{m['big_host_side_podman_save_s']}s")
    m["disk_end"] = node_disk(node)


# -- cleanup -----------------------------------------------------------------------------------
def cleanup() -> None:
    if KEEP:
        print("--keep: leaving clusters, proxy, network and images in place")
        return
    for p in proxies:
        p.terminate()
    if not podman_alive():
        print("CLEANUP BLOCKED: podman unreachable; outstanding:", created_clusters, PROXY, NET)
        return
    for name, kind in created_clusters:
        delete_cluster(name, kind)
    sh(["podman", "rm", "-f", PROXY], check=False)
    imgs = sh(["podman", "images", "-q", "--filter", f"label={LABEL}"], check=False).stdout.split()
    if imgs:
        sh(["podman", "rmi", "-f", *sorted(set(imgs))], check=False)
    sh(["podman", "network", "rm", NET], check=False)
    shutil.rmtree(OUT / "store", ignore_errors=True)
    shutil.rmtree(OUT / "store-host", ignore_errors=True)
    shutil.rmtree(OUT / "app-ctx", ignore_errors=True)
    print("cleanup done")


def snapshot(tag: str) -> None:
    parts = []
    for args in (["ps", "-a", "--format", "{{.Names}}"],
                 ["images", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"],
                 ["volume", "ls", "--format", "{{.Name}}"],
                 ["network", "ls", "--format", "{{.Name}}"]):
        parts.append("## podman " + " ".join(args[:2]) + "\n" + sh(["podman", *args]).stdout)
    (OUT / f"podman-{tag}.txt").write_text("\n".join(parts))


def main() -> int:
    global KEEP
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", choices=["modern", "legacy", "both"], default="both")
    ap.add_argument("--measure", action="store_true")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    KEEP = a.keep
    if not podman_alive():
        print("podman is unreachable: not starting")
        return 1
    OUT.mkdir(exist_ok=True)
    (OUT / "requests.jsonl").unlink(missing_ok=True)
    shutil.rmtree(OUT / "store", ignore_errors=True)
    snapshot("before")
    atexit.register(cleanup)
    sh(["podman", "network", "create", NET])
    write_config(node_names={})
    start_proxy()
    t_all = time.monotonic()
    profiles = ["modern", "legacy"] if a.profile == "both" else [a.profile]
    for profile in profiles:
        build("localhost/poc-app:dev", "v0")
        name, node, kc = create_cluster(profile)
        cfg = node_exec(node, "containerd --version; containerd config dump | "
                        "grep -A1 'registry\\]'").stdout
        info(f"[{profile}] containerd", " | ".join(x.strip() for x in cfg.splitlines()))
        reference_matrix(profile, node)
        if profile == "legacy":
            legacy_unlisted_host(node)
        undeclared_pod(profile, kc, node)
        local_loop(profile, kc, node)
        if a.measure and profile == "modern":
            measure(kc, node, name, PROFILES[profile]["kind"])
        delete_cluster(name, PROFILES[profile]["kind"])
        created_clusters.remove((name, PROFILES[profile]["kind"]))
        update_config(lambda c: c.update(local={"localhost/poc-app:dev": "localhost/poc-app:dev"}))
    hermetic()
    numbers["total_s"] = round(time.monotonic() - t_all, 1)
    (OUT / "numbers.json").write_text(json.dumps(numbers, indent=1))
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed; numbers in "
          f"{OUT / 'numbers.json'}; proxy log in {OUT / 'requests.jsonl'}")
    cleanup()
    atexit.unregister(cleanup)
    snapshot("after")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
