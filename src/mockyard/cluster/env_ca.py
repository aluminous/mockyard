"""The environment CA in a cluster (docs/tls.md, "In a cluster").

The CA is created on the host by `up`/`wire` in `.mockyard/<env>/share/ca/` (core/ca.py
`load_or_create`; it survives `down` and is replaced only by `down --purge`), or is the
topology's `tls.ca`. Two things carry it into the clusters:

- Secret `mockyard-system/mockyard-ca` (`ca.pem`, `ca-key.pem`): mounted into the emulator Pod
  only, whose components serve their HTTPS listeners from it (`serve <component> --ca-dir`).
  The Pod template carries the CA's fingerprint, so a different CA rolls the Pod.
- ConfigMap `mockyard-ca` (`ca.pem`, `ca-bundle.pem`) in every namespace of every cluster, the
  way Kubernetes publishes `kube-root-ca.crt`: the application's manifest mounts it.
  `ca-bundle.pem` is certifi's Mozilla roots (the version Mockyard's lock pins), the
  corporate CA `doctor --export-ca` wrote to `<workspace>/.tools/corp-ca.pem` when there is
  one (the host's trust has it too: one CA override, not two), and the CA, for the variables
  that replace a client's store; the host's own roots would be the wrong base for Linux
  containers.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from mockyard.cluster.kubectl import Kubectl
from mockyard.core.ca import CA, CA_BUNDLE, CA_CERT, CA_KEY, load_or_create, load_provided
from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL, SYSTEM_NAMESPACE
from mockyard.core.trust import CORP_CA, bundle_pems, pem_blocks

NAME = "mockyard-ca"
"""The Secret (in mockyard-system) and the ConfigMap (in every namespace)."""
MOUNT = "/mockyard/ca"
"""Where the emulator Pod mounts the Secret (`--ca-dir`)."""
FINGERPRINT = "mockyard.dev/ca-fingerprint"
"""Annotation on the Secret and on the emulator Pod template."""


def ca_dir(share: Path) -> Path:
    return share / "ca"


def environment_ca(share: Path, provided: Any = None, *, create: bool = True) -> CA | None:
    """The environment's CA: the topology's `tls.ca` (`provided`, a CASpec), else the one in
    `share/ca`, created there when missing (`create=False`: None instead, for read-only
    callers such as `status`)."""
    if provided is not None:
        return load_provided(cert_file=provided.cert, key_file=provided.key, label="tls.ca")
    d = ca_dir(share)
    if not create and not (d / CA_KEY).is_file():
        return None
    return load_or_create(d)


def ca_file(share: Path, provided: Any = None) -> Path:
    """The CA certificate on the host (what `yard.mocks.ca_file` returns)."""
    return Path(provided.cert) if provided is not None else ca_dir(share) / CA_CERT


def corp_cas(workspace: Path | None) -> tuple[Path, list[str]]:
    """`<workspace>/.tools/corp-ca.pem` (written by `mockyard doctor --export-ca`, also part
    of the host's trust: core/trust.py) and its certificates; none when it is absent."""
    path = (workspace or Path.cwd()) / CORP_CA
    found = pem_blocks(path.read_text(errors="replace")) if path.is_file() else []
    return path, bundle_pems(found)


def bundle(ca: CA, workspace: Path | None = None) -> str:
    """certifi's roots, the exported corporate CA(s) and the CA, de-duplicated (the
    ConfigMap's `ca-bundle.pem`)."""
    import certifi

    roots = pem_blocks(Path(certifi.where()).read_text())
    return "".join(bundle_pems([*roots, *corp_cas(workspace)[1], ca.pem()]))


def secret(ca: CA) -> dict[str, Any]:
    from cryptography.hazmat.primitives import serialization

    key = ca.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption()).decode()
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": NAME, "namespace": SYSTEM_NAMESPACE,
                     "labels": {MANAGED_BY_LABEL: MANAGED_BY},
                     "annotations": {FINGERPRINT: ca.fingerprint}},
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode()
                 for k, v in ((CA_CERT, ca.pem()), (CA_KEY, key))},
    }


def configmaps(ca: CA, namespaces: list[str],
               workspace: Path | None = None) -> list[dict[str, Any]]:
    data = {CA_CERT: ca.pem(), CA_BUNDLE: bundle(ca, workspace)}
    return [{
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": NAME, "namespace": ns, "labels": {MANAGED_BY_LABEL: MANAGED_BY},
                     "annotations": {FINGERPRINT: ca.fingerprint}},
        "data": data,
    } for ns in namespaces]


def publish(kubectl: Kubectl, ca: CA, workspace: Path | None = None) -> list[str]:
    """ConfigMap `mockyard-ca` in every active namespace of one cluster (server-side apply:
    the bundle is too large for a last-applied annotation). Returns the namespaces."""
    items = kubectl.get_json("namespaces", timeout=30).get("items", [])
    namespaces = sorted(i["metadata"]["name"] for i in items
                        if (i.get("status") or {}).get("phase", "Active") == "Active")
    if namespaces:
        kubectl.apply(configmaps(ca, namespaces, workspace), server_side=True)
    return namespaces


def deployed_fingerprint(kubectl: Kubectl) -> str | None:
    """The fingerprint on the hub's Secret, or None when there is none."""
    obj = kubectl.get_optional("secret", NAME, namespace=SYSTEM_NAMESPACE, timeout=15)
    return None if obj is None else (obj["metadata"].get("annotations") or {}).get(FINGERPRINT)
