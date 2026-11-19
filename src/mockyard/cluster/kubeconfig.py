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
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mockyard.cluster.kubectl import Kubectl, namespace_manifest
from mockyard.cluster.topology import KubeconfigSpec, RbacSpec, ServiceAccountRef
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


TOKEN_FOR_LABEL = "mockyard.io/token-for"


def token_secrets(kubectl: Kubectl, sa: ServiceAccountRef) -> list[str]:
    """The token Secrets Mockyard made for `sa`, oldest first. A legacy token is a JWT of the
    Secret's name and the account (not the Secret's uid), so a Secret re-created under the
    same name carries the same token again: each rotation uses a new name."""
    res = kubectl.run("get", "secret", "-n", sa.namespace, "-l",
                      f"{TOKEN_FOR_LABEL}={sa.name}", "-o", "json", timeout=60)
    items = (res.json() if res.stdout.strip() else {}).get("items") or []
    items.sort(key=lambda o: (o["metadata"].get("creationTimestamp", ""),
                              o["metadata"]["name"]))
    return [o["metadata"]["name"] for o in items]


def _new_token_secret(kubectl: Kubectl, sa: ServiceAccountRef) -> str:
    name = f"{sa.name}-mockyard-token-{secrets.token_hex(3)}"[:253]
    obj = _token_secret(sa.namespace, sa.name, name)
    obj["metadata"]["labels"][TOKEN_FOR_LABEL] = sa.name
    kubectl.apply([obj])
    return name


def _token_data(kubectl: Kubectl, ns: str, secret: str, what: str,
                timeout: float) -> dict[str, str]:
    def token_data() -> dict[str, str] | None:
        data = kubectl.get_json("secret", secret, namespace=ns).get("data") or {}
        return data if data.get("token") and data.get("ca.crt") else None

    return wait_until(token_data, timeout=timeout, interval=1.0, what=what)


def _token_secret(sa_ns: str, sa_name: str, secret: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "kubernetes.io/service-account-token",
        "metadata": {
            "name": secret,
            "namespace": sa_ns,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY},
            "annotations": {"kubernetes.io/service-account.name": sa_name},
        },
    }


def service_account_manifests(
    sa: ServiceAccountRef | None = None, rbac: RbacSpec | None = None
) -> list[dict[str, Any]]:
    """The ServiceAccount, its RBAC and its token Secret in one cluster. Without `sa`:
    Mockyard's own `kube-system/mockyard-hub`, bound to `cluster-admin`. With `sa`: its
    namespace, the ServiceAccount and, with `rbac`, the binding (and the ClusterRole of inline
    rules, and the namespaces bound in). A binding to a role your manifests define is valid
    before that role exists (it grants nothing until then), so none of this waits for them."""
    labels = {MANAGED_BY_LABEL: MANAGED_BY}
    if sa is None:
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
                "subjects": [{"kind": "ServiceAccount", "name": SA_NAME,
                              "namespace": SA_NAMESPACE}],
            },
            _token_secret(SA_NAMESPACE, SA_NAME, TOKEN_SECRET),
        ]
    out: list[dict[str, Any]] = [namespace_manifest(sa.namespace), {
        "apiVersion": "v1", "kind": "ServiceAccount",
        "metadata": {"name": sa.name, "namespace": sa.namespace, "labels": labels}}]
    if rbac is not None:
        rbac_api = "rbac.authorization.k8s.io/v1"
        name = binding_name(sa)
        if rbac.rules is not None:
            out.append({"apiVersion": rbac_api, "kind": "ClusterRole",
                        "metadata": {"name": name, "labels": labels}, "rules": rbac.rules})
            ref = {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": name}
        else:
            assert rbac.role is not None
            ref = {"apiGroup": "rbac.authorization.k8s.io", "kind": rbac.role.kind,
                   "name": rbac.role.name}
        subjects = [{"kind": "ServiceAccount", "name": sa.name, "namespace": sa.namespace}]
        if not rbac.namespaces:
            out.append({"apiVersion": rbac_api, "kind": "ClusterRoleBinding",
                        "metadata": {"name": name, "labels": labels},
                        "roleRef": ref, "subjects": subjects})
        for ns in rbac.namespaces:
            out.append(namespace_manifest(ns))
            out.append({"apiVersion": rbac_api, "kind": "RoleBinding",
                        "metadata": {"name": name, "namespace": ns, "labels": labels},
                        "roleRef": ref, "subjects": subjects})
    return out  # the token Secret: `issue_credentials` (a new name per token)


def binding_name(sa: ServiceAccountRef) -> str:
    """The ClusterRole (inline rules) and the bindings Mockyard creates for `sa`."""
    return f"mockyard:{sa.namespace}:{sa.name}"


def issue_credentials(kubectl: Kubectl, node: str, *, timeout: float = 90.0,
                      sa: ServiceAccountRef | None = None,
                      rbac: RbacSpec | None = None) -> ClusterCredentials:
    """Create the service account in one cluster (and its token Secret, unless it has one)
    and return credentials for `node`."""
    kubectl.apply(service_account_manifests(sa, rbac))
    if sa is None:
        ns, secret = SA_NAMESPACE, TOKEN_SECRET
    else:
        ns = sa.namespace
        current = token_secrets(kubectl, sa)
        secret = current[-1] if current else _new_token_secret(kubectl, sa)
    data = _token_data(kubectl, ns, secret, f"token Secret in {node}", timeout)
    token = base64.b64decode(data["token"]).decode()
    kubectl.runner.redactor.add(token)
    return ClusterCredentials(
        server=f"https://{node}:{API_PORT}", ca_data=data["ca.crt"], token=token
    )


def read_credentials(kubectl: Kubectl, server: str,
                     sa: ServiceAccountRef | None = None) -> ClusterCredentials | None:
    """The token and CA of the service account `issue_credentials` created (read only), with
    `server`; None while wiring has not created them."""
    if sa is None:
        ns, name = SA_NAMESPACE, TOKEN_SECRET
    else:
        current = token_secrets(kubectl, sa)
        if not current:
            return None
        ns, name = sa.namespace, current[-1]
    secret = kubectl.get_optional("secret", name, namespace=ns)
    data = (secret or {}).get("data") or {}
    if not data.get("token") or not data.get("ca.crt"):
        return None
    token = base64.b64decode(data["token"]).decode()
    kubectl.runner.redactor.add(token)
    return ClusterCredentials(server=server, ca_data=data["ca.crt"], token=token)


def rotate_credentials(kubectl: Kubectl, node: str, sa: ServiceAccountRef,
                       rbac: RbacSpec | None, *, timeout: float = 90.0) -> ClusterCredentials:
    """A new token for `sa`: a token Secret under a new name, then the old ones are deleted
    (the API server stops accepting their tokens within its 10 s token cache: they are
    looked up on every request); returns the new credentials."""
    kubectl.apply(service_account_manifests(sa, rbac))
    old = token_secrets(kubectl, sa)
    name = _new_token_secret(kubectl, sa)
    data = _token_data(kubectl, sa.namespace, name, f"new token Secret in {node}", timeout)
    for gone in old:
        kubectl.run("delete", "secret", gone, "-n", sa.namespace, "--ignore-not-found",
                    "--wait=true", timeout=60)
    token = base64.b64decode(data["token"]).decode()
    kubectl.runner.redactor.add(token)
    return ClusterCredentials(server=f"https://{node}:{API_PORT}", ca_data=data["ca.crt"],
                              token=token)


def revoke_token(kubectl: Kubectl, sa: ServiceAccountRef) -> None:
    """Delete `sa`'s token Secrets: the token stops working; the next `wire` (or rotation)
    makes a new one, under a new name."""
    for name in token_secrets(kubectl, sa):
        kubectl.run("delete", "secret", name, "-n", sa.namespace, "--ignore-not-found",
                    "--wait=true", timeout=60)


def missing_role(kubectl: Kubectl, rbac: RbacSpec | None) -> str | None:
    """The `rbac.role` your manifests should define, when it does not exist (else None)."""
    if rbac is None or rbac.role is None:
        return None
    role = rbac.role
    if role.kind == "ClusterRole":
        found = kubectl.get_optional("clusterrole", role.name) is not None
        return None if found else f"ClusterRole {role.name}"
    gone = [ns for ns in rbac.namespaces
            if kubectl.get_optional("role", role.name, namespace=ns) is None]
    return f"Role {role.name} in namespace(s) {', '.join(gone)}" if gone else None


def can_i(kubectl: Kubectl, sa: ServiceAccountRef | None, namespace: str) -> str:
    """`kubectl auth can-i --list` for the entry's service account in `namespace` (the
    cluster's admin kubeconfig impersonates it)."""
    user = (sa.user if sa is not None else f"system:serviceaccount:{SA_NAMESPACE}:{SA_NAME}")
    return kubectl.run("auth", "can-i", "--list", f"--as={user}", "-n", namespace,
                       timeout=60).stdout


def credential_files(spec: KubeconfigSpec,
                     credentials: Mapping[str, ClusterCredentials]) -> dict[str, bytes]:
    """`<context>.token`, `<context>.ca.crt` (PEM) and `<context>.server` per context."""
    out: dict[str, bytes] = {}
    for ctx, key in spec.contexts.items():
        cred = credentials[key]
        out[f"{ctx}.token"] = cred.token.encode()
        out[f"{ctx}.ca.crt"] = base64.b64decode(cred.ca_data)
        out[f"{ctx}.server"] = cred.server.encode()
    return out


def files_secret(spec: KubeconfigSpec, files: Mapping[str, bytes]) -> dict[str, Any]:
    assert spec.files is not None
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": spec.files, "namespace": spec.namespace,
                     "labels": {MANAGED_BY_LABEL: MANAGED_BY}},
        "data": {k: base64.b64encode(v).decode() for k, v in sorted(files.items())},
    }


def write_private_files(folder: Path, files: Mapping[str, bytes]) -> None:
    """Replace `folder`'s files with `files` (folder 0700, files 0600)."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    for old in folder.iterdir():
        if old.name not in files:
            old.unlink()
    for name, data in files.items():
        tmp = folder / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, folder / name)


def current_server(kubeconfig: Path) -> str:
    """The server of a kubeconfig file's current context (a host kubeconfig written by Kind)."""
    doc = yaml.safe_load(kubeconfig.read_text()) or {}
    ctx = next(c["context"] for c in doc["contexts"] if c["name"] == doc["current-context"])
    return next(c["cluster"]["server"] for c in doc["clusters"] if c["name"] == ctx["cluster"])


def host_file_name(spec: KubeconfigSpec) -> str:
    """`<namespace>.<secret>.yaml`: cluster keys have no dot, so never a per-cluster file."""
    return f"{spec.namespace}.{spec.secret}.yaml"


def host_files_name(spec: KubeconfigSpec) -> str:
    """`<namespace>.<files or secret>`: the folder of an entry's credential files."""
    return f"{spec.namespace}.{spec.files or spec.secret}"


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
