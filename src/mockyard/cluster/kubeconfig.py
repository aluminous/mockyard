"""Kubeconfigs for workloads in the hub: service-account credentials from each target cluster.

In every cluster a `kubeconfigs` entry references, Mockyard creates ServiceAccount
`kube-system/mockyard-hub` bound to `cluster-admin` and an explicit
`kubernetes.io/service-account-token` Secret (this also works on Kubernetes 1.21). It reads the
token and CA from that Secret and builds a kubeconfig whose clusters, users and contexts are named
exactly as requested, with servers `https://<node>:6443` (runtime DNS names, which are in the
API-server certificate). The kubeconfig is stored as a Secret in the hub.

`mockyard kubeconfig --secret` builds the same document for the host, on demand: the same
names, CA and service-account tokens, with each cluster's server taken from its host admin
kubeconfig (`https://127.0.0.1:<port>`, also in the API-server certificate). It is written to
`.mockyard/<env>/kubeconfig/<namespace>.<secret>.yaml` (mode 0600), never under `share/`.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mockyard.cluster.kubectl import Kubectl
from mockyard.cluster.topology import KubeconfigSpec
from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL
from mockyard.core.readiness import wait_until

SA_NAMESPACE = "kube-system"
SA_NAME = "mockyard-hub"
TOKEN_SECRET = "mockyard-hub-token"
API_PORT = 6443


@dataclass(frozen=True)
class ClusterCredentials:
    server: str
    ca_data: str  # base64, as in certificate-authority-data
    token: str


def service_account_manifests() -> list[dict[str, Any]]:
    labels = {MANAGED_BY_LABEL: MANAGED_BY}
    return [
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": SA_NAME, "namespace": SA_NAMESPACE, "labels": labels},
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": SA_NAME, "labels": labels},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": "cluster-admin",
            },
            "subjects": [{"kind": "ServiceAccount", "name": SA_NAME, "namespace": SA_NAMESPACE}],
        },
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "kubernetes.io/service-account-token",
            "metadata": {
                "name": TOKEN_SECRET,
                "namespace": SA_NAMESPACE,
                "labels": labels,
                "annotations": {"kubernetes.io/service-account.name": SA_NAME},
            },
        },
    ]


def issue_credentials(kubectl: Kubectl, node: str, *, timeout: float = 90.0) -> ClusterCredentials:
    """Create the service account in one cluster and return credentials for `node`."""
    kubectl.apply(service_account_manifests())

    def token_data() -> dict[str, str] | None:
        secret = kubectl.get_json("secret", TOKEN_SECRET, namespace=SA_NAMESPACE)
        data = secret.get("data") or {}
        return data if data.get("token") and data.get("ca.crt") else None

    data = wait_until(token_data, timeout=timeout, interval=1.0, what=f"token Secret in {node}")
    token = base64.b64decode(data["token"]).decode()
    kubectl.runner.redactor.add(token)
    return ClusterCredentials(
        server=f"https://{node}:{API_PORT}", ca_data=data["ca.crt"], token=token
    )


def read_credentials(kubectl: Kubectl, server: str) -> ClusterCredentials | None:
    """The token and CA of the service account `issue_credentials` created (read only), with
    `server`; None while wiring has not created them."""
    secret = kubectl.get_optional("secret", TOKEN_SECRET, namespace=SA_NAMESPACE)
    data = (secret or {}).get("data") or {}
    if not data.get("token") or not data.get("ca.crt"):
        return None
    token = base64.b64decode(data["token"]).decode()
    kubectl.runner.redactor.add(token)
    return ClusterCredentials(server=server, ca_data=data["ca.crt"], token=token)


def current_server(kubeconfig: Path) -> str:
    """The server of a kubeconfig file's current context (a host kubeconfig written by Kind)."""
    doc = yaml.safe_load(kubeconfig.read_text()) or {}
    ctx = next(c["context"] for c in doc["contexts"] if c["name"] == doc["current-context"])
    return next(c["cluster"]["server"] for c in doc["clusters"] if c["name"] == ctx["cluster"])


def host_file_name(spec: KubeconfigSpec) -> str:
    """`<namespace>.<secret>.yaml`: cluster keys have no dot, so never a per-cluster file."""
    return f"{spec.namespace}.{spec.secret}.yaml"


def write_private(path: Path, kubeconfig: Mapping[str, Any]) -> None:
    """Write `kubeconfig` with mode 0600 (via a temp file, so never readable by others)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        yaml.safe_dump(dict(kubeconfig), f, sort_keys=False)
    os.chmod(tmp, 0o600)  # an old temp file keeps its mode through O_CREAT
    os.replace(tmp, path)


def build_kubeconfig(
    spec: KubeconfigSpec, credentials: Mapping[str, ClusterCredentials]
) -> dict[str, Any]:
    """Kubeconfig with one cluster/user/context per context name. `credentials` is keyed by
    cluster key; several context names may point at the same cluster (single-cluster mode)."""
    clusters, users, contexts = [], [], []
    for ctx, cluster_key in spec.contexts.items():
        cred = credentials[cluster_key]
        clusters.append(
            {
                "name": ctx,
                "cluster": {"server": cred.server, "certificate-authority-data": cred.ca_data},
            }
        )
        users.append({"name": ctx, "user": {"token": cred.token}})
        contexts.append({"name": ctx, "context": {"cluster": ctx, "user": ctx}})
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "preferences": {},
        "clusters": clusters,
        "users": users,
        "contexts": contexts,
        "current-context": spec.effective_current_context,
    }


def kubeconfig_secret(spec: KubeconfigSpec, kubeconfig: Mapping[str, Any]) -> dict[str, Any]:
    text = yaml.safe_dump(dict(kubeconfig), sort_keys=False)
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {
            "name": spec.secret,
            "namespace": spec.namespace,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY},
        },
        # `data`, not `stringData`: server-side apply tracks `data` reliably on updates.
        "data": {spec.key: base64.b64encode(text.encode()).decode()},
    }
