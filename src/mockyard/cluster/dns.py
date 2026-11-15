"""Production-like hostnames through CoreDNS `rewrite` rules.

Each exposed hostname gets its own server block in a managed section at the end of the Corefile:

    # BEGIN mockyard managed block (do not edit)
    release-api.corp.test:53 {
        errors
        rewrite name exact release-api.corp.test my-demo-hub-control-plane answer auto
        forward . /etc/resolv.conf
        cache 5
    }
    # END mockyard managed block

The rewrite targets the hub node's runtime DNS name (answered by the runtime's DNS server), so no
IP address is baked in. Patching is idempotent and leaves the rest of the Corefile untouched.
After a change CoreDNS is restarted (not left to the `reload` plugin's interval). `rollout status`
returns once the new pods are Ready, but the old pods keep answering with the old Corefile while
they terminate (kube-proxy still routes to them), so the apply step also waits until the old pods
are deleted. Callers then verify with many consecutive in-cluster lookups, because one success
proves nothing while old pods may still answer (docs/poc-findings/multicluster.md). Apply CoreDNS
changes before long-lived workloads start: JVM clients cache negative answers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from mockyard.cluster.kubectl import Kubectl
from mockyard.core import timing
from mockyard.core.errors import MockyardError

BEGIN = "# BEGIN mockyard managed block (do not edit)"
END = "# END mockyard managed block"
_BLOCK_RE = re.compile(rf"\n*{re.escape(BEGIN)}\n.*?{re.escape(END)}\n?", re.DOTALL)
COREDNS_NAMESPACE = "kube-system"
COREDNS_SELECTOR = "k8s-app=kube-dns"


@dataclass(frozen=True, order=True)
class RewriteRule:
    hostname: str
    target: str


# `rewrite ... answer auto` needs CoreDNS >= 1.10; older ones (1.8 in Kubernetes 1.21) get the
# equivalent regex form with an explicit answer rewrite.
ANSWER_AUTO_SINCE = (1, 10)


def _rewrite_lines(r: RewriteRule, legacy: bool) -> list[str]:
    if not legacy:
        return [f"    rewrite name exact {r.hostname} {r.target} answer auto"]
    host, target = (n.replace(".", "\\.") for n in (r.hostname, r.target))
    return [
        "    rewrite stop {",
        f"        name regex ^{host}\\.$ {r.target}.",
        f"        answer name ^{target}\\.$ {r.hostname}.",
        "    }",
    ]


def render_block(rules: Sequence[RewriteRule], *, legacy: bool = False) -> str:
    lines = [BEGIN]
    for r in sorted(rules):
        lines += [
            f"{r.hostname}:53 {{",
            "    errors",
            *_rewrite_lines(r, legacy),
            "    forward . /etc/resolv.conf",
            "    cache 5",
            "}",
        ]
    lines.append(END)
    return "\n".join(lines) + "\n"


def coredns_version(image: str) -> tuple[int, ...]:
    """`registry.k8s.io/coredns/coredns:v1.11.3` -> (1, 11, 3); unknown -> (0,)."""
    m = re.search(r":v?(\d+)\.(\d+)(?:\.(\d+))?", image.rsplit("/", 1)[-1])
    return tuple(int(x) for x in m.groups() if x is not None) if m else (0,)


def strip_block(corefile: str) -> str:
    return _BLOCK_RE.sub("\n", corefile).rstrip("\n") + "\n"


# In-cluster aliases: a hostname answered with a Service's cluster IP. These rewrites must sit in
# the main `.:53` block, where the `kubernetes` plugin answers the rewritten name.
ALIAS_BEGIN = "    # BEGIN mockyard aliases (do not edit)"
ALIAS_END = "    # END mockyard aliases"
_ALIAS_RE = re.compile(rf"{re.escape(ALIAS_BEGIN)}\n.*?{re.escape(ALIAS_END)}\n", re.DOTALL)
_MAIN_RE = re.compile(r"^\.:53\s*\{[ \t]*\n", re.MULTILINE)


@dataclass(frozen=True, order=True)
class AliasRule:
    """`hostname` resolves to Service `target` (`<svc>.<ns>.svc.cluster.local`)."""

    hostname: str
    target: str


def _alias_lines(r: AliasRule, legacy: bool) -> list[str]:
    if not legacy:
        return [f"    rewrite name exact {r.hostname} {r.target} answer auto"]
    host, target = (n.replace(".", "\\.") for n in (r.hostname, r.target))
    return [
        "    rewrite stop {",
        f"        name regex ^{host}\\.$ {r.target}.",
        f"        answer name ^{target}\\.$ {r.hostname}.",
        "    }",
    ]


def patch_aliases(corefile: str, aliases: Sequence[AliasRule], *, legacy: bool = False) -> str:
    base = _ALIAS_RE.sub("", corefile)
    if not aliases:
        return base
    m = _MAIN_RE.search(base)
    if m is None:
        raise MockyardError("the CoreDNS Corefile has no `.:53 {` server block to add aliases to")
    lines = [ALIAS_BEGIN]
    for r in sorted(aliases):
        lines += _alias_lines(r, legacy)
    lines.append(ALIAS_END)
    return base[: m.end()] + "\n".join(lines) + "\n" + base[m.end() :]


def managed_aliases(corefile: str) -> list[AliasRule]:
    m = _ALIAS_RE.search(corefile)
    if not m:
        return []
    found = re.findall(r"rewrite name exact (\S+) (\S+) answer auto", m.group(0))
    found += [
        (h.replace("\\.", ".").strip("^$").removesuffix("\\").rstrip("."), t.rstrip("."))
        for h, t in re.findall(r"name regex \^(\S+)\$ (\S+)", m.group(0))
    ]
    return sorted(AliasRule(h.replace("\\", "").rstrip("."), t) for h, t in found)


def patch_corefile(
    corefile: str,
    rules: Sequence[RewriteRule],
    *,
    legacy: bool = False,
    aliases: Sequence[AliasRule] = (),
) -> str:
    """Replace (or remove, when empty) both managed sections; keep everything else."""
    base = strip_block(patch_aliases(corefile, aliases, legacy=legacy))
    if not rules:
        return base
    return base + "\n" + render_block(rules, legacy=legacy)


def managed_rules(corefile: str) -> list[RewriteRule]:
    """The rewrite rules currently in the managed section."""
    m = _BLOCK_RE.search(corefile)
    if not m:
        return []
    block = m.group(0)
    found = re.findall(r"rewrite name exact (\S+) (\S+) answer auto", block)
    for zone, target in re.findall(
        r"^(\S+):53 \{\n(?:.*\n)*?\s+name regex \S+ (\S+)\.$", block, re.MULTILINE
    ):
        found.append((zone, target))
    return sorted(RewriteRule(h, t) for h, t in found)


def apply_rewrites(
    kubectl: Kubectl,
    rules: Sequence[RewriteRule],
    *,
    aliases: Sequence[AliasRule] = (),
    timeout: float = 180,
    transform: Callable[[str], str] | None = None,
    before_restart: Callable[[], None] | None = None,
) -> bool:
    """Patch the coredns ConfigMap; on change restart CoreDNS and wait for the rollout.

    `transform` applies further managed edits (egress, cluster/egress.py) in the same change,
    so CoreDNS restarts once; `before_restart` runs just before the restart (the egress
    collector reads the old pods' query logs, which the restart discards).
    Returns True if the Corefile changed.
    """
    with timing.span("read corefile"):
        cm = kubectl.get_json("configmap", "coredns", namespace=COREDNS_NAMESPACE)
        current = cm["data"]["Corefile"]
        legacy = False
        if rules or aliases:
            deploy = kubectl.get_json("deployment", "coredns", namespace=COREDNS_NAMESPACE)
            image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
            legacy = coredns_version(image) < ANSWER_AUTO_SINCE
    new = patch_corefile(current, rules, legacy=legacy, aliases=aliases)
    if transform is not None:
        new = transform(new)
    if new == current:
        return False
    if before_restart is not None:
        with timing.span("collect egress logs"):
            before_restart()
    with timing.span("patch and restart", rules=len(rules), aliases=len(aliases)):
        pods = kubectl.get_json("pods", "-l", COREDNS_SELECTOR, namespace=COREDNS_NAMESPACE)
        old_pods = [f"pod/{p['metadata']['name']}" for p in pods.get("items", [])]
        kubectl.run(
            "patch",
            "configmap",
            "coredns",
            "-n",
            COREDNS_NAMESPACE,
            "--type",
            "merge",
            "-p",
            json.dumps({"data": {"Corefile": new}}),
        )
        kubectl.run("rollout", "restart", "deployment/coredns", "-n", COREDNS_NAMESPACE)
    with timing.span("restart rollout"):
        kubectl.rollout_status("deployment/coredns", namespace=COREDNS_NAMESPACE,
                               timeout=timeout)
    if old_pods:
        with timing.span("old pods deleted", pods=len(old_pods)):
            kubectl.run(
                "wait",
                *old_pods,
                "-n",
                COREDNS_NAMESPACE,
                "--for=delete",
                f"--timeout={int(timeout)}s",
                timeout=timeout + 15,
            )
    return True
