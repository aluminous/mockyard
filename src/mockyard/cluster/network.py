"""Pod/service subnet allocation and the per-environment runtime network.

Subnet scheme (deterministic, from the cluster's position `i` in the topology file, 0-based):

    pod subnet      10.<100 + 10*i>.0.0/16
    service subnet  10.<101 + 10*i>.0.0/16

so the hub listed first gets 10.100/10.101, the next cluster 10.110/10.111, and so on up to
i = 15 (10.250/10.251). Every cluster may override either value (`pod_subnet`,
`service_subnet`). All subnets in one environment must be pairwise disjoint. The ranges stay
clear of Podman's default networks (10.88.0.0/16, 10.89.x.0/24).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from ipaddress import IPv4Network

MAX_DEFAULT_INDEX = 15


@dataclass(frozen=True)
class Subnets:
    pod: IPv4Network
    service: IPv4Network


def default_subnets(index: int) -> Subnets:
    if not 0 <= index <= MAX_DEFAULT_INDEX:
        raise ValueError(
            f"no default subnets for cluster #{index + 1}; at most {MAX_DEFAULT_INDEX + 1} "
            "clusters get default subnets, set pod_subnet and service_subnet explicitly"
        )
    base = 100 + 10 * index
    return Subnets(IPv4Network(f"10.{base}.0.0/16"), IPv4Network(f"10.{base + 1}.0.0/16"))


def allocate_subnets(
    clusters: Sequence[tuple[str, IPv4Network | None, IPv4Network | None]],
) -> dict[str, Subnets]:
    """Allocate subnets for `(key, pod_override, service_override)` in topology order.

    Raises ValueError naming the two clusters whose subnets overlap.
    """
    result: dict[str, Subnets] = {}
    for i, (key, pod, svc) in enumerate(clusters):
        if pod is None or svc is None:
            try:
                d = default_subnets(i)
            except ValueError as e:
                raise ValueError(f"clusters.{key}: {e}") from None
            pod, svc = pod or d.pod, svc or d.service
        result[key] = Subnets(pod, svc)
    used: list[tuple[str, IPv4Network]] = []
    for key, s in result.items():
        for what, net in (("pod_subnet", s.pod), ("service_subnet", s.service)):
            for other, onet in used:
                if net.overlaps(onet):
                    raise ValueError(f"clusters.{key}.{what} {net} overlaps {onet} used by {other}")
            used.append((f"{key}.{what}", net))
    return result
