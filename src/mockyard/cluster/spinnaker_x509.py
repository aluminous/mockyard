"""Gate x509 client certificates for workloads in the hub (topology `spinnaker.client_certs`).

Each entry `{user, namespace, secret, roles}` becomes Secret `<namespace>/<secret>` of type
`kubernetes.io/tls` with `tls.crt`, `tls.key` and `ca.crt`, signed with the test CA in the
consumer's `emulators.config` folder (`spinnaker/x509/`, written by `mockyard spinnaker x509
init`; `auth.yaml` `x509.dir` moves it), applied by `wire` next to the accounts kubeconfig
Secret, the way `kubeconfigs` Secrets are. The same files stay on this machine under
`.mockyard/<env>/kubeconfig/spinnaker-x509/<namespace>.<secret>/` for local tools (removed by
`down`); a certificate is re-issued only when the CA or the entry changed.

The emulator container binds the x509 API port on all interfaces (`MOCKYARD_SPINNAKER_X509_HOST`)
and the `spinnaker` Service carries port 8085 (`x509`), so `https://gate:8085` reaches it in
the hub when `auth.yaml` keeps the default port.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from mockyard.cluster.topology import SpinnakerSpec
from mockyard.core.errors import MockyardError
from mockyard.core.naming import MANAGED_BY, MANAGED_BY_LABEL

X509_PORT = 8085
"""Gate's API port convention; the hub Service port for the emulator's x509 listener."""


def ca_dir(config_dir: Path | None) -> Path | None:
    if config_dir is None:
        return None
    from mockyard_emulators.spinnaker.auth import AuthConfig

    root = config_dir / "spinnaker"
    auth = AuthConfig.load(root / "auth.yaml")
    return auth.x509.dir if auth.x509 is not None else root / "x509"


def client_cert_secrets(spec: SpinnakerSpec, config_dir: Path | None, cache: Path
                        ) -> list[dict[str, Any]]:
    """The Secrets for `spec.client_certs` (issued or reused from `cache`)."""
    if not spec.client_certs:
        return []
    from mockyard_emulators.spinnaker import x509
    from mockyard_emulators.spinnaker.auth import AuthConfig

    ca = ca_dir(config_dir)
    if ca is None or not (ca / x509.CA_CERT).is_file() or not (ca / x509.CA_KEY).is_file():
        raise MockyardError(
            "spinnaker.client_certs: no test CA in the emulators.config folder",
            hint="run `mockyard spinnaker x509 init --config <emulators.config folder>` "
                 "and enable x509 in config/spinnaker/auth.yaml")
    auth = AuthConfig.load(ca.parent / "auth.yaml") if (ca.parent / "auth.yaml").is_file() \
        else AuthConfig()
    oid = (auth.x509.role_oid if auth.x509 else None) or x509.DEFAULT_ROLE_OID
    ca_pem = (ca / x509.CA_CERT).read_bytes()
    out = []
    for entry in spec.client_certs:
        folder = cache / f"{entry.namespace}.{entry.secret}"
        stamp = hashlib.sha256(ca_pem + json.dumps(
            [entry.user, entry.roles, oid]).encode()).hexdigest()
        marker = folder / "issued-for"
        stem = "client"
        if not marker.is_file() or marker.read_text() != stamp:
            issued = x509.issue(ca, entry.user, folder, roles=entry.roles, role_oid=oid)
            issued.cert.replace(folder / f"{stem}.pem")
            issued.key.replace(folder / f"{stem}-key.pem")
            marker.write_text(stamp)
        data = {"tls.crt": folder / f"{stem}.pem", "tls.key": folder / f"{stem}-key.pem",
                "ca.crt": folder / x509.CA_CERT}
        out.append({
            "apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/tls",
            "metadata": {"name": entry.secret, "namespace": entry.namespace,
                         "labels": {MANAGED_BY_LABEL: MANAGED_BY}},
            "data": {k: base64.b64encode(p.read_bytes()).decode() for k, p in data.items()},
        })
    return out
