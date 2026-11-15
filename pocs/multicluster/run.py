#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PoC: three Kind clusters under Podman, cross-cluster names, Rollouts notifications.

Answers M0 PoC items 1 (modern), 3 and 4 (Rollouts 1.8.3) from docs/plan.md.
Throwaway code. Stdlib only. Run:  uv run pocs/multicluster/run.py [--keep] [--skip-solo]
Everything this script creates is named myd-poc-* and is deleted on exit (unless --keep).
"""

from __future__ import annotations

import argparse
import atexit
import base64
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OUT = HERE / "out"
KIND = REPO / ".tools/bin/kind-v0.31.0"
NODE_IMAGE = (
    "kindest/node:v1.31.14@sha256:6f86cf509dbb42767b6e79debc3f2c32e4ee01386f0489b3b2be24b0a55aac2b"
)
NET = "myd-poc-net"  # dedicated runtime network (never touch the shared "kind" network)
SOLO_NET = "myd-poc-solo-net"
SOLO = "myd-poc-solo"
HUB = "myd-poc-hub"
TA = "myd-poc-ta"
TB = "myd-poc-tb"
SUBNETS = {
    HUB: ("10.110.0.0/16", "10.111.0.0/16"),
    TA: ("10.120.0.0/16", "10.121.0.0/16"),
    TB: ("10.130.0.0/16", "10.131.0.0/16"),
}
TARGETS = {TA: "target-a", TB: "target-b"}
SINK_NODEPORT = 30080
PROD_NAME = "release-api.corp.test"  # CoreDNS hosts entry -> hub node IP
PROD_NAME_RW = "release-api-rw.corp.test"  # CoreDNS rewrite -> hub runtime name
ROLLOUTS_VERSION = "v1.8.3"
ROLLOUTS_SHA256 = {
    "install.yaml": "6f4f581dab41450ca623a03d246156fa7fa79901f7f01693c5df66f7557fc145",
    "notifications-install.yaml": "9d5e2517516abf8040f9b9b5fc0f3cecc8a0e576f83b7d265455b328e99cdb81",
}
# Optional folder holding the two manifests, used only when the download fails.
ROLLOUTS_VENDORED = os.environ.get("ROLLOUTS_VENDORED")
PY_IMAGE = "docker.io/library/python:3.12-alpine"
KUBECTL_IMAGE = "registry.k8s.io/kubectl:v1.31.14"
NGINX_IMAGE = "docker.io/library/nginx:1.27.5-alpine"

RESULTS: list[dict] = []  # per-check results
M: dict = {}  # measurements
CREATED_CLUSTERS: list[str] = []
CREATED_NETS: list[str] = []
KEEP = False


# ---------------------------------------------------------------- helpers
def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def check(name: str, ok: bool, detail: str = "", assert_: bool = True) -> bool:
    tag = ("PASS" if ok else "FAIL") if assert_ else ("INFO-OK" if ok else "INFO-NO")
    RESULTS.append({"check": name, "ok": ok, "asserted": assert_, "detail": detail})
    print(f"{tag}: {name}" + (f" -- {detail}" if detail else ""), flush=True)
    return ok


def kind_env(net: str = NET) -> dict:
    env = dict(os.environ)
    env["KIND_EXPERIMENTAL_PROVIDER"] = "podman"
    env["KIND_EXPERIMENTAL_PODMAN_NETWORK"] = net
    return env


def run(cmd, *, check_=True, env=None, input_=None, timeout=600) -> subprocess.CompletedProcess:
    p = subprocess.run(
        cmd, env=env, input=input_, capture_output=True, text=True, timeout=timeout
    )
    if check_ and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n{p.stdout}\n{p.stderr}")
    return p


def kcfg(cluster: str) -> Path:
    return OUT / f"kubeconfig-{cluster}"


def kc(cluster: str, *args, input_=None, check_=True, timeout=300) -> str:
    p = run(["kubectl", "--kubeconfig", str(kcfg(cluster)), *args], input_=input_, check_=check_, timeout=timeout)
    return p.stdout


def apply(cluster: str, obj, server_side=False) -> None:
    docs = obj if isinstance(obj, list) else [obj]
    data = json.dumps({"apiVersion": "v1", "kind": "List", "items": docs})
    args = ["apply", "-f", "-"] + (["--server-side", "--force-conflicts"] if server_side else [])
    kc(cluster, *args, input_=data)


def vm(cmd: str, timeout=60) -> str:
    return run(["podman", "machine", "ssh", cmd], timeout=timeout).stdout


def vm_mem_used_mib() -> dict:
    out = vm("free -m")
    for line in out.splitlines():
        if line.startswith("Mem:"):
            f = line.split()
            return {"total": int(f[1]), "used": int(f[2]), "buff_cache": int(f[5]), "available": int(f[6])}
    return {}


def node_stats() -> dict:
    out = run(["podman", "stats", "--no-stream", "--format", "json"]).stdout
    res = {}
    for s in json.loads(out or "[]"):
        name = s.get("name") or s.get("Name")
        res[name] = s.get("mem_usage") or s.get("MemUsage")
    return res


def inotify_usage() -> dict:
    lim = vm("sysctl -n fs.inotify.max_user_instances fs.inotify.max_user_watches").split()
    inst = vm("sudo sh -c 'ls -l /proc/*/fd/ 2>/dev/null | grep -c anon_inode:inotify'").strip()
    watches = vm("sudo sh -c 'cat /proc/*/fdinfo/* 2>/dev/null | grep -c \"^inotify wd\"'").strip()
    return {
        "max_user_instances": int(lim[0]),
        "max_user_watches": int(lim[1]),
        "instances_in_use_all_users": int(inst or 0),
        "watches_in_use_all_users": int(watches or 0),
    }


def podman_ip(container: str, net: str = NET) -> str:
    out = run(["podman", "inspect", container, "--format", "json"]).stdout
    nets = json.loads(out)[0]["NetworkSettings"]["Networks"]
    return nets[net]["IPAddress"]


def wait_for(fn, timeout: float, interval: float = 2.0, what: str = ""):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for {what}: {last}")


# ---------------------------------------------------------------- cluster lifecycle
def kind_config(cluster: str | None) -> str:
    cfg = {
        "kind": "Cluster",
        "apiVersion": "kind.x-k8s.io/v1alpha4",
        "nodes": [{"role": "control-plane", "image": NODE_IMAGE}],
    }
    if cluster in SUBNETS:
        pod, svc = SUBNETS[cluster]
        cfg["networking"] = {"podSubnet": pod, "serviceSubnet": svc}
    path = OUT / f"kind-{cluster}.json"
    path.write_text(json.dumps(cfg, indent=2))
    return str(path)


def create_cluster(name: str, net: str = NET) -> dict:
    CREATED_CLUSTERS.append(name)
    t0 = time.time()
    p = run(
        [str(KIND), "create", "cluster", "--name", name, "--config", kind_config(name),
         "--kubeconfig", str(kcfg(name)), "--wait", "240s"],
        env=kind_env(net), check_=False, timeout=900,
    )
    return {"name": name, "rc": p.returncode, "seconds": round(time.time() - t0, 1),
            "stderr_tail": "\n".join((p.stderr or "").splitlines()[-15:])}


def delete_cluster(name: str, net: str = NET) -> None:
    run([str(KIND), "delete", "cluster", "--name", name, "--kubeconfig", str(kcfg(name))],
        env=kind_env(net), check_=False, timeout=300)


def net_exists(name: str) -> bool:
    return run(["podman", "network", "exists", name], check_=False).returncode == 0


def cleanup() -> None:
    if KEEP:
        log(f"--keep: leaving clusters {CREATED_CLUSTERS} and networks {CREATED_NETS + [NET]}")
        return
    log("teardown: deleting clusters and networks")
    for c in list(dict.fromkeys(CREATED_CLUSTERS)):
        delete_cluster(c, SOLO_NET if c == SOLO else NET)
    for n in [NET, SOLO_NET]:
        if net_exists(n):
            run(["podman", "network", "rm", n], check_=False)
    left = run(["podman", "ps", "-a", "--filter", "name=myd-poc-", "--format", "{{.Names}}"], check_=False).stdout.strip()
    log(f"teardown done; leftover myd-poc containers: {left or 'none'}")


# ---------------------------------------------------------------- stages
def stage_versions() -> None:
    M["versions"] = {
        "podman_client": run(["podman", "version", "--format", "{{.Client.Version}}"]).stdout.strip(),
        "podman_server": run(["podman", "version", "--format", "{{.Server.Version}}"]).stdout.strip(),
        "kind": run([str(KIND), "version"], env=kind_env()).stdout.strip(),
        "kubectl": run(["kubectl", "version", "--client", "-o", "json"]).stdout and json.loads(
            run(["kubectl", "version", "--client", "-o", "json"]).stdout)["clientVersion"]["gitVersion"],
        "node_image": NODE_IMAGE,
        "vm": vm("cat /etc/os-release | grep PRETTY_NAME").strip(),
    }
    log(f"versions: {M['versions']}")
    M["inotify_before"] = inotify_usage()
    M["mem_before"] = vm_mem_used_mib()
    M["containers_before"] = run(["podman", "ps", "--format", "{{.Names}}"]).stdout.split()
    log(f"before: mem={M['mem_before']} inotify={M['inotify_before']} containers={M['containers_before']}")


def stage_solo() -> None:
    log("solo: creating one cluster alone for a baseline (own network, created by kind)")
    if net_exists(SOLO_NET):
        run(["podman", "network", "rm", SOLO_NET], check_=False)
    r = create_cluster(SOLO, SOLO_NET)
    M["solo_create"] = r
    check("solo cluster create", r["rc"] == 0, f"{r['seconds']}s")
    if r["rc"] == 0:
        time.sleep(30)
        M["solo_mem"] = {"vm": vm_mem_used_mib(), "node": node_stats().get(f"{SOLO}-control-plane")}
        log(f"solo idle memory: {M['solo_mem']}")
    delete_cluster(SOLO, SOLO_NET)
    CREATED_CLUSTERS.remove(SOLO)
    if net_exists(SOLO_NET):
        run(["podman", "network", "rm", SOLO_NET], check_=False)


def stage_parallel_create() -> None:
    # Race test: the network does NOT exist; three kind processes all try to create it.
    if net_exists(NET):
        run(["podman", "network", "rm", NET])
    log("parallel: creating hub + two targets at once, network absent (race test)")
    t0 = time.time()
    with cf.ThreadPoolExecutor(3) as ex:
        results = list(ex.map(create_cluster, [HUB, TA, TB]))
    wall = round(time.time() - t0, 1)
    M["parallel_create"] = {"wall_seconds": wall, "clusters": results}
    nets = [n for n in run(["podman", "network", "ls", "--format", "{{.Name}}"]).stdout.split() if n.startswith(NET)]
    M["networks_after_race"] = nets
    failed = [r for r in results if r["rc"] != 0]
    check("parallel create without pre-created network (race)", not failed,
          f"wall {wall}s; per-cluster {[r['seconds'] for r in results]}; networks {nets}"
          + (f"; failures: {[(r['name'], r['stderr_tail']) for r in failed]}" if failed else ""),
          assert_=False)
    if failed:
        # Fallback: pre-create the network, then retry the failed clusters.
        if not net_exists(NET):
            run(["podman", "network", "create", NET])
        # Delete all three and measure a clean 3-way parallel create on the pre-created network.
        for c in [HUB, TA, TB]:
            delete_cluster(c)
        t1 = time.time()
        with cf.ThreadPoolExecutor(3) as ex:
            retry = list(ex.map(create_cluster, [HUB, TA, TB]))
        M["parallel_create_retry"] = {"wall_seconds": round(time.time() - t1, 1), "clusters": retry}
        failed = [r for r in retry if r["rc"] != 0]
    check("three clusters created in parallel (network pre-created if the race failed)", not failed,
          json.dumps(M.get("parallel_create_retry", {}).get("wall_seconds", wall)))
    if failed:
        raise SystemExit(1)
    net = json.loads(run(["podman", "network", "inspect", NET]).stdout)[0]
    M["network"] = {"subnets": [s["subnet"] for s in net["subnets"]], "dns_enabled": net.get("dns_enabled")}
    for c in [HUB, TA, TB]:
        server = json.loads(kc(c, "config", "view", "-o", "json"))["clusters"][0]["cluster"]["server"]
        internal = run([str(KIND), "get", "kubeconfig", "--internal", "--name", c], env=kind_env()).stdout
        isrv = re.search(r"server:\s*(\S+)", internal).group(1)
        pod_cidr = json.loads(kc(c, "get", "nodes", "-o", "json"))["items"][0]["spec"]["podCIDR"]
        svc_ip = json.loads(kc(c, "get", "svc", "kubernetes", "-o", "json"))["spec"]["clusterIP"]
        ok = pod_cidr.startswith(SUBNETS[c][0].rsplit(".", 2)[0]) and svc_ip.startswith(SUBNETS[c][1].rsplit(".", 2)[0])
        check(f"{c}: own kubeconfig + distinct subnets", ok,
              f"host server {server}; internal server {isrv}; podCIDR {pod_cidr}; kubernetes svc {svc_ip}; node IP {podman_ip(c + '-control-plane')}")
        M.setdefault("internal_servers", {})[c] = isrv
    p = run([str(KIND), "get", "clusters"], env=kind_env(), check_=False)
    check("`kind get clusters` works with these clusters present", p.returncode == 0,
          " ".join((p.stdout + p.stderr).split())[-300:], assert_=False)
    certs = run(["podman", "exec", f"{TA}-control-plane", "sh", "-c",
                 "openssl x509 -in /etc/kubernetes/pki/apiserver.crt -noout -ext subjectAltName 2>/dev/null || "
                 "openssl x509 -in /etc/kubernetes/pki/apiserver.crt -noout -text | grep -A1 'Subject Alternative'"], check_=False).stdout
    M["apiserver_san_ta"] = " ".join(certs.split())
    check("target API cert SAN contains <name>-control-plane", f"{TA}-control-plane" in certs, M["apiserver_san_ta"][:200])


def stage_memory(label: str, settle: int = 45) -> None:
    time.sleep(settle)
    M[f"mem_{label}"] = {"vm": vm_mem_used_mib(), "nodes": {k: v for k, v in node_stats().items() if k.startswith("myd-poc-")}}
    M[f"inotify_{label}"] = inotify_usage()
    log(f"memory[{label}]: {M[f'mem_{label}']}; inotify: {M[f'inotify_{label}']}")


def runtime_dns_from_node() -> None:
    # Diagnostic: can the node container itself resolve the other node names via aardvark-dns?
    out = run(["podman", "exec", f"{HUB}-control-plane", "sh", "-c",
               f"cat /etc/resolv.conf; getent hosts {TA}-control-plane; getent hosts {TB}-control-plane"], check_=False)
    M["hub_node_resolv"] = out.stdout
    check("hub node container resolves target node names (aardvark-dns)", f"{TA}-control-plane" in out.stdout and f"{TB}-control-plane" in out.stdout,
          " | ".join(out.stdout.split("\n")), assert_=False)


PROBE_PY = r"""
import json, socket, ssl, sys, time, urllib.request
out = {}
for name in sys.argv[2:]:
    t = time.time()
    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(name, None, socket.AF_INET)})
        out[name] = {"ok": True, "addrs": addrs, "ms": round((time.time()-t)*1000, 1)}
    except Exception as e:
        out[name] = {"ok": False, "err": repr(e), "ms": round((time.time()-t)*1000, 1)}
mode = sys.argv[1]
if mode == "stable":
    fails, total = [], 0
    for i in range(40):
        for name in sys.argv[2:]:
            total += 1
            try:
                socket.getaddrinfo(name, None, socket.AF_INET)
            except Exception as e:
                fails.append([i, name, repr(e)])
        time.sleep(0.05)
    out["_stable"] = {"lookups": total, "failures": len(fails), "first_failures": fails[:5]}
if mode.startswith("http:") or mode.startswith("https:"):
    try:
        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(mode, timeout=5, context=ctx) as r:
            out["_http"] = {"ok": True, "status": r.status, "body": r.read(300).decode()}
    except Exception as e:
        # an HTTP error status still proves reachability
        code = getattr(e, "code", None)
        out["_http"] = {"ok": code is not None, "status": code, "err": repr(e)[:300]}
print(json.dumps(out))
"""


def probe_pod(cluster: str) -> None:
    apply(cluster, [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "mockyard"}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "probe", "namespace": "mockyard"},
         "data": {"probe.py": PROBE_PY}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "probe", "namespace": "mockyard"},
         "spec": {"containers": [{"name": "p", "image": PY_IMAGE, "command": ["sleep", "100000"],
                                  "volumeMounts": [{"name": "s", "mountPath": "/probe"}]}],
                  "volumes": [{"name": "s", "configMap": {"name": "probe"}}]}},
    ])


def run_probe(cluster: str, mode: str, *names: str) -> dict:
    out = kc(cluster, "-n", "mockyard", "exec", "probe", "--", "python3", "/probe/probe.py", mode, *names, timeout=120)
    return json.loads(out.strip().splitlines()[-1])


SINK_PY = r"""
import json, socket, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
REQS = []
class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def _rec(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace")
        r = {"t": time.time(), "method": self.command, "path": self.path, "client": self.client_address[0],
             "headers": dict(self.headers.items()), "body": body}
        REQS.append(r); print(json.dumps(r), flush=True); self._send(200, {"ok": True})
    def do_GET(self):
        if self.path == "/_requests": return self._send(200, REQS)
        if self.path == "/ping": return self._send(200, {"pong": True, "host": socket.gethostname(), "client": self.client_address[0]})
        self._rec()
    do_POST = do_PUT = do_PATCH = _rec
    def log_message(self, *a): pass
ThreadingHTTPServer(("", 8080), H).serve_forever()
"""


def deploy_sink() -> None:
    labels = {"app": "sink"}
    apply(HUB, [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "sink", "namespace": "mockyard"}, "data": {"sink.py": SINK_PY}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "sink", "namespace": "mockyard"},
         "spec": {"replicas": 1, "selector": {"matchLabels": labels}, "template": {"metadata": {"labels": labels}, "spec": {
             "containers": [{"name": "sink", "image": PY_IMAGE, "command": ["python3", "-u", "/app/sink.py"],
                             "ports": [{"containerPort": 8080}], "readinessProbe": {"httpGet": {"path": "/ping", "port": 8080}},
                             "volumeMounts": [{"name": "app", "mountPath": "/app"}]}],
             "volumes": [{"name": "app", "configMap": {"name": "sink"}}]}}}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "sink", "namespace": "mockyard"},
         "spec": {"type": "NodePort", "selector": labels,
                  "ports": [{"port": 80, "targetPort": 8080, "nodePort": SINK_NODEPORT}]}},
    ])


def sink_requests() -> list:
    out = kc(HUB, "-n", "mockyard", "exec", "deploy/sink", "--", "python3", "-c",
             "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/_requests').read().decode())")
    return json.loads(out)


def stage_reachability() -> None:
    for c in [HUB, TA, TB]:
        probe_pod(c)
    deploy_sink()
    for c in [HUB, TA, TB]:
        kc(c, "-n", "mockyard", "wait", "--for=condition=Ready", "pod/probe", "--timeout=300s", timeout=320)
    kc(HUB, "-n", "mockyard", "rollout", "status", "deploy/sink", "--timeout=300s", timeout=320)

    # --- 2a: hub pod -> target API by runtime name
    hub_dns = run_probe(HUB, f"https://{TA}-control-plane:6443/version", f"{TA}-control-plane", f"{TB}-control-plane")
    M["hub_pod_dns"] = hub_dns
    runtime_ok_hub = hub_dns[f"{TA}-control-plane"]["ok"] and hub_dns[f"{TB}-control-plane"]["ok"]
    check("2a hub pod resolves <target>-control-plane via runtime DNS", runtime_ok_hub, json.dumps(hub_dns)[:400], assert_=False)
    # --- 2b: target pod -> hub NodePort by runtime name
    t_dns = {}
    for t in TARGETS:
        t_dns[t] = run_probe(t, f"http://{HUB}-control-plane:{SINK_NODEPORT}/ping", f"{HUB}-control-plane")
    M["target_pod_dns"] = t_dns
    runtime_ok_t = all(v[f"{HUB}-control-plane"]["ok"] and v["_http"]["ok"] for v in t_dns.values())
    check("2b target pods reach hub NodePort via http://<hub>-control-plane:30080", runtime_ok_t, json.dumps(t_dns)[:500], assert_=False)
    M["runtime_dns_works"] = runtime_ok_hub and runtime_ok_t

    hub_ip = podman_ip(f"{HUB}-control-plane")
    node_ips = {c: podman_ip(f"{c}-control-plane") for c in [HUB, TA, TB]}
    M["node_ips"] = node_ips

    # --- fallback / production-like names via CoreDNS in the targets (always tested)
    for t in TARGETS:
        extra_hosts = "" if M["runtime_dns_works"] else f"        {hub_ip} {HUB}-control-plane\n"
        patch_coredns(t, f"""
corp.test:53 {{
    errors
    rewrite name exact {PROD_NAME_RW} {HUB}-control-plane answer auto
    hosts {{
        {hub_ip} {PROD_NAME}
{extra_hosts}        fallthrough
    }}
    forward . /etc/resolv.conf
    cache 5
}}
""", hosts_main=None if M["runtime_dns_works"] else {f"{HUB}-control-plane": hub_ip})
    if not M["runtime_dns_works"]:
        patch_coredns(HUB, "", hosts_main={f"{TA}-control-plane": node_ips[TA], f"{TB}-control-plane": node_ips[TB]})
    for t in TARGETS:
        # Stability check: 40 lookups of each new name, 50 ms apart, through the cluster DNS
        # Service; every one must succeed (an old CoreDNS pod would answer NXDOMAIN).
        st = run_probe(t, "stable", PROD_NAME, PROD_NAME_RW)
        M.setdefault("coredns_stability", {})[t] = st["_stable"]
        check(f"{t}: new CoreDNS names resolve 40/40 times right after apply", st["_stable"]["failures"] == 0,
              json.dumps(st["_stable"]))
        r1 = run_probe(t, f"http://{PROD_NAME}:{SINK_NODEPORT}/ping", PROD_NAME)
        r2 = run_probe(t, f"http://{PROD_NAME_RW}:{SINK_NODEPORT}/ping", PROD_NAME_RW)
        M.setdefault("prod_name", {})[t] = {"hosts": r1, "rewrite": r2}
        check(f"{t}: {PROD_NAME} (CoreDNS hosts -> hub node IP) reaches hub NodePort", r1[PROD_NAME]["ok"] and r1["_http"]["ok"], json.dumps(r1)[:300])
        check(f"{t}: {PROD_NAME_RW} (CoreDNS rewrite -> runtime name) reaches hub NodePort", r2[PROD_NAME_RW]["ok"] and r2["_http"]["ok"], json.dumps(r2)[:300],
              assert_=M["runtime_dns_works"])
    if not M["runtime_dns_works"]:
        r = run_probe(HUB, f"https://{TA}-control-plane:6443/version", f"{TA}-control-plane", f"{TB}-control-plane")
        check("2a fallback: hub pod resolves target names via CoreDNS hosts", r[f"{TA}-control-plane"]["ok"], json.dumps(r)[:300])
        for t in TARGETS:
            r = run_probe(t, f"http://{HUB}-control-plane:{SINK_NODEPORT}/ping", f"{HUB}-control-plane")
            check(f"2b fallback: {t} reaches hub via CoreDNS hosts", r["_http"]["ok"], json.dumps(r)[:300])

    # --- 2a: hub kubectl with SA tokens via generated kubeconfig Secret
    kubeconfig = {"apiVersion": "v1", "kind": "Config", "clusters": [], "users": [], "contexts": [], "current-context": "target-a"}
    for t, ctx in TARGETS.items():
        apply(t, [
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "mockyard-hub", "namespace": "kube-system"}},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding", "metadata": {"name": "mockyard-hub"},
             "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
             "subjects": [{"kind": "ServiceAccount", "name": "mockyard-hub", "namespace": "kube-system"}]},
            {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/service-account-token",
             "metadata": {"name": "mockyard-hub-token", "namespace": "kube-system",
                          "annotations": {"kubernetes.io/service-account.name": "mockyard-hub"}}},
        ])
        data = wait_for(lambda t=t: (json.loads(kc(t, "-n", "kube-system", "get", "secret", "mockyard-hub-token", "-o", "json")).get("data") or {}).get("token")
                        and json.loads(kc(t, "-n", "kube-system", "get", "secret", "mockyard-hub-token", "-o", "json"))["data"],
                        60, what="SA token")
        kubeconfig["clusters"].append({"name": ctx, "cluster": {"server": M["internal_servers"][t], "certificate-authority-data": data["ca.crt"]}})
        kubeconfig["users"].append({"name": ctx, "user": {"token": base64.b64decode(data["token"]).decode()}})
        kubeconfig["contexts"].append({"name": ctx, "context": {"cluster": ctx, "user": ctx}})
    app_kcfg = OUT / "app-kubeconfig.json"
    app_kcfg.write_text(json.dumps(kubeconfig, indent=2))
    app_kcfg.chmod(0o600)
    apply(HUB, {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "app-kubeconfig", "namespace": "mockyard"},
                "stringData": {"config": json.dumps(kubeconfig)}})
    for ctx in TARGETS.values():
        job = f"kubectl-{ctx}"
        kc(HUB, "-n", "mockyard", "delete", "job", job, "--ignore-not-found")
        apply(HUB, {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": job, "namespace": "mockyard"},
                    "spec": {"backoffLimit": 0, "template": {"spec": {"restartPolicy": "Never", "containers": [{
                        "name": "k", "image": KUBECTL_IMAGE,
                        "args": ["--kubeconfig=/kube/config", f"--context={ctx}", "get", "ns", "-o", "name"],
                        "volumeMounts": [{"name": "kc", "mountPath": "/kube", "readOnly": True}]}],
                        "volumes": [{"name": "kc", "secret": {"secretName": "app-kubeconfig"}}]}}}})
        try:
            kc(HUB, "-n", "mockyard", "wait", "--for=condition=Complete", f"job/{job}", "--timeout=240s", timeout=260)
            ok = True
        except RuntimeError:
            ok = False
        logs = kc(HUB, "-n", "mockyard", "logs", f"job/{job}", check_=False)
        M.setdefault("hub_kubectl", {})[ctx] = logs.strip().splitlines()
        check(f"2a hub pod: kubectl --context {ctx} get ns", ok and "namespace/kube-system" in logs, " ".join(logs.split())[:200])


def patch_coredns(cluster: str, extra_block: str, hosts_main: dict | None = None) -> None:
    cm = json.loads(kc(cluster, "-n", "kube-system", "get", "cm", "coredns", "-o", "json"))
    corefile = cm["data"]["Corefile"]
    if hosts_main:
        entries = "".join(f"        {ip} {name}\n" for name, ip in hosts_main.items())
        corefile = corefile.replace("    prometheus :9153", f"    hosts {{\n{entries}        fallthrough\n    }}\n    prometheus :9153", 1)
    corefile = corefile + extra_block
    cm["data"]["Corefile"] = corefile
    for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields"):
        cm["metadata"].pop(k, None)
    cm["metadata"].pop("annotations", None)
    apply(cluster, cm)
    (OUT / f"Corefile-{cluster}").write_text(corefile)
    # Deterministic apply: restart, wait for the rollout, then wait until the OLD pods are deleted.
    # `rollout status` returns while old pods are still in their 5 s lameduck and kube-proxy still
    # sends them about half the queries; they answer NXDOMAIN for names only the new Corefile
    # knows (reproduced: ~40 NXDOMAIN in the first ~0.9 s after `rollout status`, 0 after the
    # old pods are gone).
    old_pods = kc(cluster, "-n", "kube-system", "get", "pods", "-l", "k8s-app=kube-dns", "-o", "name").split()
    t0 = time.time()
    kc(cluster, "-n", "kube-system", "rollout", "restart", "deploy/coredns")
    kc(cluster, "-n", "kube-system", "rollout", "status", "deploy/coredns", "--timeout=180s", timeout=200)
    if old_pods:
        kc(cluster, "-n", "kube-system", "wait", "--for=delete", *old_pods, "--timeout=120s", timeout=140)
    M.setdefault("coredns_apply_seconds", {})[cluster] = round(time.time() - t0, 1)


# ---------------------------------------------------------------- Rollouts notifications
def rollouts_manifest(name: str) -> Path:
    d = OUT / "rollouts"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    if not p.exists() or hashlib.sha256(p.read_bytes()).hexdigest() != ROLLOUTS_SHA256[name]:
        url = f"https://github.com/argoproj/argo-rollouts/releases/download/{ROLLOUTS_VERSION}/{name}"
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                p.write_bytes(r.read())
        except Exception as e:  # noqa: BLE001
            if not ROLLOUTS_VENDORED:
                raise SystemExit(f"download of {name} failed ({e}); set ROLLOUTS_VENDORED to a "
                                 "folder that holds it") from e
            log(f"download failed ({e}); using the copy in ROLLOUTS_VENDORED")
            shutil.copy(Path(ROLLOUTS_VENDORED) / name, p)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    if digest != ROLLOUTS_SHA256[name]:
        raise SystemExit(f"checksum mismatch for {name}: {digest}")
    return p


def notification_cm(ctx: str) -> dict:
    url = f"http://{HUB}-control-plane:{SINK_NODEPORT}/rollouts/{ctx}"
    body = ('{"cluster":"%s","event":"%s","rollout":"{{.rollout.metadata.name}}",'
            '"namespace":"{{.rollout.metadata.namespace}}","phase":"{{.rollout.status.phase}}",'
            '"message":"{{.rollout.status.message}}","currentStepIndex":"{{.rollout.status.currentStepIndex}}",'
            '"revision":"{{index .rollout.metadata.annotations `rollout.argoproj.io/revision`}}"}')
    data = {
        "service.webhook.mockyard": json.dumps({
            "url": url,
            "headers": [{"name": "Content-Type", "value": "application/json"},
                        {"name": "X-Mockyard-Cluster", "value": ctx}],
        }),
        "subscriptions": json.dumps([{
            "recipients": ["mockyard"],
            "triggers": ["on-rollout-step-completed", "on-rollout-completed", "on-rollout-aborted"],
        }]),
    }
    for ev in ["step-completed", "completed", "aborted"]:
        data[f"template.mockyard-{ev}"] = json.dumps({"webhook": {"mockyard": {"method": "POST", "body": body % (ctx, ev)}}})
        data[f"trigger.on-rollout-{ev}"] = json.dumps([{"send": [f"mockyard-{ev}"]}])
    return {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "argo-rollouts-notification-configmap", "namespace": "argo-rollouts"}, "data": data}


def rollout_obj(rev: str) -> dict:
    labels = {"app": "demo"}
    return {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout", "metadata": {"name": "demo", "namespace": "demo"},
            "spec": {"replicas": 2, "revisionHistoryLimit": 2, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": {"containers": [{
                         "name": "web", "image": NGINX_IMAGE, "ports": [{"containerPort": 80}],
                         "env": [{"name": "REV", "value": rev}]}]}},
                     "strategy": {"canary": {"steps": [{"setWeight": 50}, {"pause": {}}, {"setWeight": 100}]}}}}


def rollout_phase(t: str) -> str:
    st = json.loads(kc(t, "-n", "demo", "get", "rollout", "demo", "-o", "json")).get("status", {})
    return st.get("phase", "")


def stage_rollouts() -> None:
    inst, notif = rollouts_manifest("install.yaml"), rollouts_manifest("notifications-install.yaml")
    t0 = time.time()

    def install(t):
        kc(t, "create", "namespace", "argo-rollouts", check_=False)
        kc(t, "apply", "--server-side", "-n", "argo-rollouts", "-f", str(inst), timeout=300)
        kc(t, "apply", "--server-side", "-n", "argo-rollouts", "-f", str(notif), timeout=120)
        kc(t, "-n", "argo-rollouts", "rollout", "status", "deploy/argo-rollouts", "--timeout=300s", timeout=320)

    with cf.ThreadPoolExecutor(2) as ex:
        list(ex.map(install, TARGETS))
    M["rollouts_install_seconds"] = round(time.time() - t0, 1)
    check("Rollouts 1.8.3 + notifications installed in both targets", True, f"{M['rollouts_install_seconds']}s")
    stage_memory("after_rollouts")

    for t, ctx in TARGETS.items():
        apply(t, notification_cm(ctx), server_side=True)
        kc(t, "create", "namespace", "demo", check_=False)
        apply(t, rollout_obj("1"))
    for t in TARGETS:
        wait_for(lambda t=t: rollout_phase(t) == "Healthy", 300, 3, f"{t} rollout v1 Healthy")
    check("demo Rollout v1 Healthy in both targets", True)

    # update -> canary step 0 (setWeight 50) completes -> indefinite pause
    for t in TARGETS:
        apply(t, rollout_obj("2"))
    for t in TARGETS:
        wait_for(lambda t=t: rollout_phase(t) == "Paused", 300, 3, f"{t} rollout v2 Paused")
    # promote (what `kubectl argo rollouts promote` does for a step pause)
    for t in TARGETS:
        kc(t, "-n", "demo", "patch", "rollout", "demo", "--type=merge", "--subresource=status", "-p", '{"status":{"pauseConditions":null}}')
    for t in TARGETS:
        wait_for(lambda t=t: rollout_phase(t) == "Healthy", 300, 3, f"{t} rollout v2 Healthy after promote")
    check("demo Rollout v2 promoted to Healthy in both targets", True)

    # abort path: v3 -> paused -> abort
    for t in TARGETS:
        apply(t, rollout_obj("3"))
    for t in TARGETS:
        wait_for(lambda t=t: rollout_phase(t) == "Paused", 300, 3, f"{t} rollout v3 Paused")
        kc(t, "-n", "demo", "patch", "rollout", "demo", "--type=merge", "--subresource=status", "-p", '{"status":{"abort":true}}')
    for t in TARGETS:
        wait_for(lambda t=t: rollout_phase(t) == "Degraded", 300, 3, f"{t} rollout v3 Degraded after abort")
    check("demo Rollout v3 aborted (Degraded) in both targets", True)

    def got_all():
        reqs = sink_requests()
        evs = {(r["headers"].get("X-Mockyard-Cluster"), json.loads(r["body"]).get("event")) for r in reqs if r["path"].startswith("/rollouts/")}
        need = {(ctx, ev) for ctx in TARGETS.values() for ev in ["step-completed", "completed", "aborted"]}
        return reqs if need <= evs else None

    try:
        reqs = wait_for(got_all, 90, 3, "notifications at the hub sink")
    except TimeoutError:
        reqs = sink_requests()
    notes = [r for r in reqs if r["path"].startswith("/rollouts/")]
    (OUT / "sink-requests.json").write_text(json.dumps(notes, indent=2))
    M["sink_counts"] = {}
    for r in notes:
        k = f"{r['headers'].get('X-Mockyard-Cluster')}/{json.loads(r['body']).get('event')}"
        M["sink_counts"][k] = M["sink_counts"].get(k, 0) + 1
    for ctx in TARGETS.values():
        for ev in ["step-completed", "completed", "aborted"]:
            n = M["sink_counts"].get(f"{ctx}/{ev}", 0)
            check(f"hub sink received {ev} webhook from {ctx}", n > 0, f"{n} request(s)")
    if notes:
        M["sink_example"] = {k: notes[0][k] for k in ("method", "path", "headers", "body", "client")}
    for t in TARGETS:
        logs = kc(t, "-n", "argo-rollouts", "logs", "deploy/argo-rollouts", "--tail=4000", check_=False)
        notif_lines = [ln for ln in logs.splitlines() if "otif" in ln]
        (OUT / f"rollouts-notification-log-{t}.txt").write_text("\n".join(notif_lines))


def stage_health_and_inotify() -> None:
    bad = []
    for c in [HUB, TA, TB]:
        pods = json.loads(kc(c, "get", "pods", "-A", "-o", "json"))["items"]
        for p in pods:
            for cs in p.get("status", {}).get("containerStatuses", []):
                if cs.get("restartCount", 0) > 0 or not cs.get("ready"):
                    if p["metadata"]["namespace"] == "mockyard" and p["metadata"]["name"].startswith("kubectl-"):
                        continue
                    bad.append(f"{c}/{p['metadata']['namespace']}/{p['metadata']['name']} ready={cs.get('ready')} restarts={cs.get('restartCount')}")
        tmf = run(["podman", "exec", f"{c}-control-plane", "sh", "-c",
                   "journalctl --no-pager 2>/dev/null | grep -ci 'too many open files'"], check_=False).stdout.strip()
        M.setdefault("too_many_open_files", {})[c] = int(tmf or 0)
    check("no restarts / unready pods (inotify pressure symptom)", not bad, "; ".join(bad)[:400], assert_=False)
    check("no 'too many open files' in node journals", not any(M["too_many_open_files"].values()), json.dumps(M["too_many_open_files"]))


def stage_restart_test() -> None:
    """Optional: stop all three node containers, start them in reverse order, compare IPs."""
    before = {c: podman_ip(f"{c}-control-plane") for c in [HUB, TA, TB]}
    for c in [HUB, TA, TB]:
        run(["podman", "stop", f"{c}-control-plane"], timeout=120)
    for c in [TB, TA, HUB]:
        run(["podman", "start", f"{c}-control-plane"], timeout=120)
    after = {c: podman_ip(f"{c}-control-plane") for c in [HUB, TA, TB]}
    M["restart_ips"] = {"before": before, "after": after}
    check("node IPs stable across podman stop/start of node containers", before == after, json.dumps(M["restart_ips"]), assert_=False)
    try:
        for c in [HUB, TA, TB]:
            wait_for(lambda c=c: "ok" in kc(c, "get", "--raw", "/readyz", check_=False), 180, 5, f"{c} readyz")
        r = run_probe(TA, f"http://{HUB}-control-plane:{SINK_NODEPORT}/ping", f"{HUB}-control-plane")
        check("after node restart: target pod reaches hub by runtime name", r["_http"]["ok"], json.dumps(r)[:300], assert_=False)
        r = run_probe(TA, f"http://{PROD_NAME}:{SINK_NODEPORT}/ping", PROD_NAME)
        check("after node restart: CoreDNS hosts entry (static IP) still reaches hub", r["_http"]["ok"], json.dumps(r)[:300], assert_=False)
    except Exception as e:  # noqa: BLE001
        check("clusters usable after node container restart", False, repr(e)[:300], assert_=False)


# ---------------------------------------------------------------- main
def main() -> int:
    global KEEP
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="skip teardown")
    ap.add_argument("--skip-solo", action="store_true", help="skip single-cluster baseline")
    ap.add_argument("--restart-test", action="store_true", help="also stop/start node containers and compare IPs (at the end)")
    args = ap.parse_args()
    KEEP = args.keep
    OUT.mkdir(parents=True, exist_ok=True)
    # `kind get clusters` can fail under Podman 5.8 (see finding), so list node containers directly.
    existing = [n.removesuffix("-control-plane") for n in run(
        ["podman", "ps", "-a", "--filter", "label=io.x-k8s.kind.role", "--format", "{{.Names}}"]).stdout.split()]
    stale = [c for c in existing if c in (HUB, TA, TB, SOLO)]
    if stale:
        log(f"deleting stale clusters from a previous run: {stale}")
        for c in stale:
            delete_cluster(c)
    atexit.register(cleanup)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    rc = 0
    try:
        stage_versions()
        if not args.skip_solo:
            stage_solo()
        stage_parallel_create()
        stage_memory("idle")
        runtime_dns_from_node()
        stage_reachability()
        stage_rollouts()
        stage_memory("after_all", settle=10)
        stage_health_and_inotify()
        if args.restart_test:
            stage_restart_test()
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
