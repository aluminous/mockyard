"""Names of everything Mockyard creates in the container runtime.

- Kind cluster: `my-<env>-<cluster>`; its single node container: `my-<env>-<cluster>-control-plane`.
  The node name is also the runtime DNS name other clusters use, so it must be a DNS label
  (at most 63 characters). That leaves 45 characters for `<env>` plus `<cluster>`.
- Runtime network: `mockyard-<env>`.
"""

from __future__ import annotations

import re

DNS_LABEL_MAX = 63
_LABEL_RE = re.compile(r"^[a-z]([a-z0-9-]*[a-z0-9])?$")
_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")

CLUSTER_PREFIX = "my-"
NODE_SUFFIX = "-control-plane"
NETWORK_PREFIX = "mockyard-"
# len("my-") + len("-") between env and cluster + len("-control-plane")
MAX_ENV_PLUS_CLUSTER = DNS_LABEL_MAX - len(CLUSTER_PREFIX) - 1 - len(NODE_SUFFIX)

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY = "mockyard"
SYSTEM_NAMESPACE = "mockyard-system"
CA_NAME = "mockyard-ca"
"""The environment CA's Secret (in mockyard-system) and ConfigMap (in every namespace)."""


def check_dns_label(value: str, what: str = "name") -> str:
    """Return `value` if it is a DNS label starting with a letter, else raise ValueError."""
    if not value:
        raise ValueError(f"{what} must not be empty")
    if len(value) > DNS_LABEL_MAX:
        raise ValueError(f"{what} {value!r} is longer than {DNS_LABEL_MAX} characters")
    if not _LABEL_RE.match(value):
        raise ValueError(
            f"{what} {value!r} must be lowercase letters, digits and '-', "
            "start with a letter and end with a letter or digit"
        )
    return value


def check_dns_name(value: str, what: str = "hostname") -> str:
    """Return `value` if it is a lowercase DNS name (RFC 1123 subdomain), else raise ValueError."""
    if not value or len(value) > 253 or not _SUBDOMAIN_RE.match(value):
        raise ValueError(f"{what} {value!r} is not a valid lowercase DNS name")
    if any(len(part) > DNS_LABEL_MAX for part in value.split(".")):
        raise ValueError(f"{what} {value!r} has a label longer than {DNS_LABEL_MAX} characters")
    return value


def check_name_lengths(env: str, cluster: str) -> None:
    if len(env) + len(cluster) > MAX_ENV_PLUS_CLUSTER:
        raise ValueError(
            f"environment name {env!r} plus cluster key {cluster!r} is "
            f"{len(env) + len(cluster)} characters; at most {MAX_ENV_PLUS_CLUSTER} fit, because "
            f"the node name {node_name(kind_cluster_name(env, cluster))!r} must be a DNS label "
            f"of at most {DNS_LABEL_MAX} characters"
        )


def kind_cluster_name(env: str, cluster: str) -> str:
    return f"{CLUSTER_PREFIX}{env}-{cluster}"


def node_name(kind_name: str) -> str:
    return f"{kind_name}{NODE_SUFFIX}"


def network_name(env: str) -> str:
    return f"{NETWORK_PREFIX}{env}"
