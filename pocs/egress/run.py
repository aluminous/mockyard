#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""PoC (M0 item 6 / M9): observe and block pod-initiated egress in a Kind cluster.

Mechanisms tested, on the modern profile (Kind 0.31, CoreDNS 1.11.3, iptables 1.8.9 legacy)
and the legacy profile (Kind 0.17, CoreDNS 1.8.0, iptables 1.8.7 legacy):

  A. CoreDNS `log` in the main block (names + client pod IP) and, for blocking, the main
     block's `forward` pointed at a local `template` server answering NXDOMAIN, with zone
     blocks forwarding only the environment's own names and allowlisted names.
  B. Packet rules in the node (its own iptables wrapper): a MOCKYARD-EGRESS chain appended to
     FORWARD (pods) and OUTPUT (node / hostNetwork) after kube-proxy's rules; internal CIDRs
     RETURN; per-(src, dst, dport) hashlimit tables as counters (/proc/net/ipt_hashlimit),
     no LOG target; REJECT in block mode.
  C. The environment network created `--internal`.

A probe pod (and a hostNetwork probe pod) does DNS + HTTP to a public name, TLS to a literal
public IP, TCP to another container on the environment network (stands in for another
cluster's node), TCP to its own node's API port, UDP DNS to the network gateway, a NodePort
from the other container, and TCP to a public IPv6 address.

Throwaway code, stdlib only. Everything is named m9poc*; deleted on exit (also on failure).
Run:  uv run pocs/egress/run.py [--only modern|legacy] [--skip-internal] [--keep]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OUT = HERE / "out"
NET = "mockyard-m9poc"
INT_NET = "mockyard-m9poc-int"
OTHER = "m9poc-other"
PY_IMAGE = "docker.io/library/python:3.12-alpine"
PROFILES = {
    "modern": (REPO / ".tools/bin/kind-v0.31.0", "localhost/mockyard/kindest-node:v1.31.14"),
    "legacy": (REPO / ".tools/bin/kind-v0.17.0", "localhost/mockyard/kindest-node:v1.21.14"),
}
POD_SUBNET, SVC_SUBNET = "10.100.0.0/16", "10.101.0.0/16"
ALLOWED = "example.org"
ENV = {"KIND_EXPERIMENTAL_PROVIDER": "podman"}
RESULTS: dict[str, object] = {}


def sh(*args: str, check: bool = True, env: dict[str, str] | None = None, timeout: float = 600,
       input: str | None = None) -> subprocess.CompletedProcess[str]:
    import os
    res = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=input,
                         env={**os.environ, **(env or {})})
    if check and res.returncode != 0:
        raise SystemExit(f"FAILED: {' '.join(args)}\n{res.stdout[-2000:]}\n{res.stderr[-2000:]}")
    return res


class Cluster:
    def __init__(self, profile: str, network: str, name: str) -> None:
        self.profile, self.network, self.name = profile, network, name
        self.kind, self.image = PROFILES[profile]
        self.node = f"{name}-control-plane"
        self.kc = OUT / f"kc-{name}"

    def kubectl(self, *args: str, check: bool = True, input: str | None = None) -> str:
        return sh("kubectl", "--kubeconfig", str(self.kc), "--request-timeout=30s", *args,
                  check=check, input=input).stdout

    def create(self) -> float:
        cfg = OUT / f"kind-{self.name}.yaml"
        cfg.write_text(json.dumps({
            "kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
            "networking": {"podSubnet": POD_SUBNET, "serviceSubnet": SVC_SUBNET},
            "nodes": [{"role": "control-plane", "image": self.image}]}))
        t0 = time.monotonic()
        sh(str(self.kind), "create", "cluster", "--name", self.name, "--config", str(cfg),
           "--kubeconfig", str(self.kc), "--wait", "240s",
           env={**ENV, "KIND_EXPERIMENTAL_PODMAN_NETWORK": self.network}, timeout=900)
        return time.monotonic() - t0

    def delete(self) -> None:
        sh(str(self.kind), "delete", "cluster", "--name", self.name, "--kubeconfig", str(self.kc),
           env=ENV, check=False, timeout=300)

    def exec(self, script: str, check: bool = True) -> str:
        return sh("podman", "exec", self.node, "sh", "-c", script, check=check).stdout

    def corefile(self) -> str:
        return json.loads(self.kubectl("-n", "kube-system", "get", "cm", "coredns", "-o",
                                       "json"))["data"]["Corefile"]

    def set_corefile(self, text: str) -> None:
        pods = self.kubectl("-n", "kube-system", "get", "pods", "-l", "k8s-app=kube-dns", "-o",
                            "name").split()
        self.kubectl("-n", "kube-system", "patch", "cm", "coredns", "--type", "merge", "-p",
                     json.dumps({"data": {"Corefile": text}}))
        self.kubectl("-n", "kube-system", "rollout", "restart", "deploy/coredns")
        self.kubectl("-n", "kube-system", "rollout", "status", "deploy/coredns",
                     "--timeout=180s")
        if pods:
            self.kubectl("-n", "kube-system", "wait", *pods, "--for=delete", "--timeout=120s",
                         check=False)

    def coredns_logs(self) -> list[str]:
        lines = []
        for p in self.kubectl("-n", "kube-system", "get", "pods", "-l", "k8s-app=kube-dns",
                              "-o", "name").split():
            lines += self.kubectl("-n", "kube-system", "logs", p).splitlines()
        return lines


# -- CoreDNS configurations -------------------------------------------------------------------
def search_domains(c: Cluster) -> list[str]:
    for line in c.exec("cat /etc/resolv.conf").splitlines():
        if line.startswith("search"):
            return line.split()[1:]
    return []


def report_corefile(base: str) -> str:
    return base.replace("    errors\n", "    errors\n    log\n", 1)


def block_corefile(base: str, c: Cluster) -> str:
    text = report_corefile(base)
    text = re.sub(r"forward \. /etc/resolv\.conf(?: \{[^}]*\})?", "forward . 127.0.0.1:5300",
                  text, count=1)
    hosts = [d for d in search_domains(c) if d != "dns.podman"]
    allowed = " ".join(f"{n}:53" for n in (c.node, OTHER, "host.containers.internal", ALLOWED))
    text += "\ndns.podman:53 {\n    errors\n    forward . /etc/resolv.conf\n    cache 30\n}\n"
    for d in hosts:
        text += (f"{d}:53 {{\n    errors\n    log\n    template ANY ANY {{\n"
                 "        rcode NXDOMAIN\n    }\n}\n")
    text += f"{allowed} {{\n    errors\n    forward . /etc/resolv.conf\n    cache 30\n}}\n"
    text += ".:5300 {\n    template ANY ANY {\n        rcode NXDOMAIN\n    }\n}\n"
    return text


LOG_RE = re.compile(r'\[INFO\] (?P<ip>[0-9a-f.:]+):\d+ - \d+ "(?P<type>\S+) IN (?P<name>\S+) '
                    r'(?P<proto>\S+) [^"]*" (?P<rcode>\S+)')


def external_queries(lines: list[str], internal_suffixes: tuple[str, ...]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in lines:
        m = LOG_RE.search(line)
        if not m or m["ip"].startswith("127."):
            continue
        name = m["name"].rstrip(".")
        if name.endswith(internal_suffixes) or name in (OTHER,) or name.endswith("-control-plane"):
            continue
        e = out.setdefault(name, {"clients": set(), "count": 0, "rcodes": set()})
        e["clients"].add(m["ip"])
        e["count"] += 1
        e["rcodes"].add(m["rcode"])
    return {k: {**v, "clients": sorted(v["clients"]), "rcodes": sorted(v["rcodes"])}
            for k, v in out.items()}


# -- packet rules -----------------------------------------------------------------------------
def apply_rules(c: Cluster, mode: str, allow: list[str]) -> None:
    subnet = json.loads(sh("podman", "network", "inspect", c.network).stdout)[0]["subnets"]
    internal = [POD_SUBNET, SVC_SUBNET, *(s["subnet"] for s in subnet), "169.254.0.0/16",
                "224.0.0.0/4", "255.255.255.255/32", "::1/128", "fe80::/10", "ff00::/8", *allow]
    sh("podman", "cp", str(HERE / "rules.sh"), f"{c.node}:/mockyard-egress-rules.sh")
    c.exec(f"sh /mockyard-egress-rules.sh {mode} {' '.join(internal)}")


def hashlimit_entries(c: Cluster) -> list[dict]:
    out = []
    text = c.exec("for f in /proc/net/ipt_hashlimit/mockyard-* /proc/net/ip6t_hashlimit/"
                  "mockyard-*; do [ -f $f ] && sed \"s|^|$(basename $f) |\" $f; done; true")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        table, left, flow, credit, cap, cost = parts[:6]
        src, _, dst = flow.partition("->")
        packets = max(1, round((int(cap) - int(credit)) / int(cost))) if int(cost) else 1
        out.append({"table": table, "src": src.rsplit(":", 1)[0], "dst": dst,
                    "expires_in_s": int(left), "packets": packets})
    return out


# -- probes -----------------------------------------------------------------------------------
def run_probe(c: Cluster, name: str, host_network: bool, gateway: str,
              nodeport: bool = False) -> tuple[dict, str]:
    args = [f"other={OTHER}", f"node={c.node}", f"gw={gateway}", f"allowed={ALLOWED}"]
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": "egress-poc"},
           "spec": {"restartPolicy": "Never", "hostNetwork": host_network,
                    "dnsPolicy": "ClusterFirstWithHostNet" if host_network else "ClusterFirst",
                    "terminationGracePeriodSeconds": 0,
                    "containers": [{"name": "c", "image": PY_IMAGE,
                                    "imagePullPolicy": "IfNotPresent",
                                    "command": ["python3", "/p/probe.py", *args],
                                    "volumeMounts": [{"name": "p", "mountPath": "/p"}]}],
                    "volumes": [{"name": "p", "configMap": {"name": "probe"}}]}}
    c.kubectl("apply", "-f", "-", input=json.dumps(pod))
    c.kubectl("-n", "egress-poc", "wait", f"pod/{name}",
              "--for=jsonpath={.status.phase}=Succeeded", "--timeout=180s")
    result = json.loads(c.kubectl("-n", "egress-poc", "logs", name).strip().splitlines()[-1])
    ip = c.kubectl("-n", "egress-poc", "get", "pod", name, "-o", "jsonpath={.status.podIP}")
    if nodeport:
        t0 = time.monotonic()
        res = sh("podman", "exec", OTHER, "sh", "-c",
                 f"wget -q -O- -T 5 http://{c.node}:30777/ >/dev/null && echo ok", check=False)
        result["nodeport from other node"] = {"ok": res.stdout.strip() == "ok",
                                              "s": round(time.monotonic() - t0, 2), "detail": ""}
    return result, ip


def show(title: str, result: dict) -> None:
    print(f"  {title}")
    for k, v in result.items():
        print(f"    {k:38} {'ok  ' if v['ok'] else 'FAIL'} {v['s']:5}s {v['detail'][:70]}")


def expect(result: dict, wanted: dict[str, bool], where: str) -> list[str]:
    bad = []
    for key, ok in wanted.items():
        hit = [k for k in result if k.startswith(key)]
        for k in hit:
            if result[k]["ok"] != ok:
                bad.append(f"{where}: {k} ok={result[k]['ok']} (expected {ok})")
            if not ok and result[k]["s"] > 1.0:
                bad.append(f"{where}: {k} failed slowly ({result[k]['s']} s)")
    return bad


def profile_run(profile: str) -> list[str]:
    print(f"\n=== profile {profile}")
    problems: list[str] = []
    name = "m9poc" if profile == "modern" else "m9pocl"
    c = Cluster(profile, NET, name)
    rec: dict[str, object] = {}
    RESULTS[profile] = rec
    try:
        rec["create_s"] = round(c.create(), 1)
        sh(str(c.kind), "load", "image-archive", str(next((REPO / ".tools/cache/images")
                                                          .glob("library_python_3.12-alpine-*"))),
           "--name", name, env=ENV)
        sh("podman", "rm", "-f", OTHER, check=False)
        sh("podman", "run", "-d", "--name", OTHER, "--network", NET, "docker.io/library/alpine:3",
           "sh", "-c", "while true; do echo hi | nc -l -p 8080; done")
        gateway = json.loads(sh("podman", "network", "inspect", NET).stdout)[0]["subnets"][0][
            "gateway"]
        rec["versions"] = {
            "iptables": c.exec("iptables --version").strip(),
            "coredns": c.kubectl("-n", "kube-system", "get", "deploy", "coredns", "-o",
                                 "jsonpath={.spec.template.spec.containers[0].image}"),
            "search": search_domains(c),
        }
        print(f"  versions: {rec['versions']}")
        c.kubectl("create", "ns", "egress-poc")
        c.kubectl("-n", "egress-poc", "create", "configmap", "probe",
                  f"--from-file=probe.py={HERE / 'probe.py'}")
        c.kubectl("-n", "egress-poc", "run", "web", f"--image={PY_IMAGE}",
                  "--image-pull-policy=IfNotPresent", "--port=8000", "--",
                  "python3", "-m", "http.server", "8000")
        c.kubectl("-n", "egress-poc", "expose", "pod", "web", "--type=NodePort", "--port=8000",
                  '--overrides={"spec":{"ports":[{"port":8000,"nodePort":30777}]}}')
        c.kubectl("-n", "egress-poc", "wait", "pod/web", "--for=condition=Ready", "--timeout=90s")
        base = c.corefile()

        r, _ = run_probe(c, "baseline", False, gateway, nodeport=True)
        show("baseline (no rules)", r)
        problems += expect(r, {"dns example.com": True, "https 1.1.1.1": True,
                               f"tcp {OTHER}": True, "nodeport": True}, f"{profile} baseline")

        # -- report mode: DNS log + counting rules
        c.set_corefile(report_corefile(base))
        apply_rules(c, "report", [])
        time.sleep(3)
        r, pod_ip = run_probe(c, "report", False, gateway, nodeport=True)
        rh, _ = run_probe(c, "report-hn", True, gateway)
        show(f"report mode, pod {pod_ip}", r)
        show("report mode, hostNetwork pod", rh)
        problems += expect(r, {"dns example.com": True, "http example.com": True,
                               "https 1.1.1.1": True, f"tcp {OTHER}": True, "nodeport": True,
                               "udp-dns gateway": True}, f"{profile} report")
        node_ip = c.exec("hostname -i").split()[0]
        q = external_queries(c.coredns_logs(), ("cluster.local", "in-addr.arpa", "ip6.arpa",
                                                "dns.podman"))
        flows = hashlimit_entries(c)
        print(f"  DNS (external names): {json.dumps(q)}")
        print(f"  packets: {json.dumps(flows)}")
        rec["report"] = {"dns": q, "flows": flows, "pod_ip": pod_ip, "node_ip": node_ip}
        if pod_ip not in q.get("example.com", {}).get("clients", []):
            problems.append(f"{profile} report: example.com not logged for {pod_ip}")
        if not any(f["src"] == pod_ip and f["dst"] == "1.1.1.1:443" for f in flows):
            problems.append(f"{profile} report: pod -> 1.1.1.1:443 not counted")
        if not any(f["src"] == node_ip and f["dst"] == "1.1.1.1:443" for f in flows):
            problems.append(f"{profile} report: hostNetwork -> 1.1.1.1:443 not counted")
        if any(f["dst"].startswith(gateway + ":") or OTHER in f["dst"] for f in flows):
            problems.append(f"{profile} report: internal traffic counted")

        # -- block mode: DNS answers NXDOMAIN for outside names, REJECT at packet level
        allow_ips = sorted({ln.split()[0] for ln in c.exec(f"getent ahostsv4 {ALLOWED}")
                            .splitlines() if ln.strip()})
        c.set_corefile(block_corefile(base, c))
        apply_rules(c, "block", [f"{ip}/32" for ip in allow_ips])
        time.sleep(3)
        r, pod_ip = run_probe(c, "block", False, gateway, nodeport=True)
        rh, _ = run_probe(c, "block-hn", True, gateway)
        show(f"block mode, pod {pod_ip} (allowlist {ALLOWED} = {allow_ips})", r)
        show("block mode, hostNetwork pod", rh)
        for res, where in ((r, "pod"), (rh, "hostNetwork")):
            problems += expect(res, {"dns example.com": False, "http example.com": False,
                                     "https 1.1.1.1": False, f"tcp {OTHER}": True,
                                     f"tcp {c.node}": True, "udp-dns gateway": True},
                               f"{profile} block {where}")
        problems += expect(r, {"nodeport": True, f"http {ALLOWED}": True}, f"{profile} block")
        flows = hashlimit_entries(c)
        q = external_queries(c.coredns_logs(), ("cluster.local", "in-addr.arpa", "ip6.arpa",
                                                "dns.podman"))
        rec["block"] = {"dns": q, "flows": flows, "pod_ip": pod_ip}
        print(f"  DNS (external names): {json.dumps(q)}")
        print(f"  packets: {json.dumps(flows)}")
        if not any(f["src"] == pod_ip and f["dst"] == "1.1.1.1:443" for f in flows):
            problems.append(f"{profile} block: blocked pod -> 1.1.1.1:443 not recorded")
        if "NXDOMAIN" not in q.get("example.com", {}).get("rcodes", []):
            problems.append(f"{profile} block: example.com NXDOMAIN not logged")
    finally:
        if not ARGS.keep:
            c.delete()
            sh("podman", "rm", "-f", OTHER, check=False)
    return problems


def internal_network_run() -> list[str]:
    print("\n=== internal network (modern)")
    sh("podman", "network", "create", "--internal", INT_NET)
    c = Cluster("modern", INT_NET, "m9poci")
    try:
        created = round(c.create(), 1)
        t0 = time.monotonic()
        host = sh("kubectl", "--kubeconfig", str(c.kc), "--request-timeout=15s", "get", "--raw",
                  "/readyz", check=False)
        inside = c.exec("kubectl --kubeconfig /etc/kubernetes/admin.conf get --raw /readyz",
                        check=False)
        lookup = c.exec("getent hosts example.com || echo no-answer", check=False).strip()
        RESULTS["internal"] = {"create_s": created, "host_api": host.returncode == 0,
                               "host_api_error": host.stderr.strip()[-120:],
                               "host_api_s": round(time.monotonic() - t0, 1),
                               "inside_api": inside.strip(), "node_lookup_example.com": lookup}
        print(f"  {RESULTS['internal']}")
        return [] if host.returncode != 0 else ["internal network: host reached the API (new?)"]
    finally:
        c.delete()
        sh("podman", "network", "rm", INT_NET, check=False)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    df = sh("podman", "machine", "ssh", "df -m / | tail -1").stdout.split()
    print(f"VM free disk: {df[3]} MiB")
    sh("podman", "network", "create", NET, check=False)
    problems: list[str] = []
    try:
        for profile in ([ARGS.only] if ARGS.only else ["modern", "legacy"]):
            problems += profile_run(profile)
        if not ARGS.skip_internal and not ARGS.only:
            problems += internal_network_run()
    finally:
        if not ARGS.keep:
            sh("podman", "network", "rm", NET, check=False)
        (OUT / "results.json").write_text(json.dumps(RESULTS, indent=2, default=str))
    print("\nproblems:" if problems else "\nPASS: all expectations held")
    for p in problems:
        print(f"  - {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=list(PROFILES))
    ap.add_argument("--skip-internal", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ARGS = ap.parse_args()
    if shutil.which("podman") is None:
        raise SystemExit("podman not found")
    sys.exit(main())
