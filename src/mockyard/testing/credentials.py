"""``yard.credentials(entry)``: a `kubeconfigs` entry's service-account credentials (cluster
backend; docs/topology.md, "Kubeconfigs for the hub")::

    creds = yard.credentials("shipwatch/shipwatch-clusters")
    print(creds.can_i("prod-use1", namespace="checkout"))   # kubectl auth can-i --list
    creds.rotate()          # new token; the old one gets 401 within ~10 s; Secrets rewritten
    creds.files()           # host folder of <context>.token/.ca.crt/.server
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class YardCredentials:
    def __init__(self, env: Any, ref: str | None) -> None:
        self.env = env
        self.spec = env.kubeconfig_entry(ref)
        self.ref = f"{self.spec.namespace}/{self.spec.secret}"

    @property
    def contexts(self) -> dict[str, str]:
        """Context name -> cluster key."""
        return dict(self.spec.contexts)

    def kubeconfig(self) -> Path:
        """The entry's kubeconfig for this machine (rewritten now)."""
        return self.env.host_kubeconfig(self.ref)

    def files(self) -> Path:
        """The entry's `<context>.token`, `.ca.crt` and `.server` files for this machine."""
        return self.env.host_credential_files(self.ref)

    def token(self, context: str) -> str:
        """The current token of `context` (read from its cluster)."""
        return (self.files() / f"{context}.token").read_text()

    def rotate(self) -> dict[str, Any]:
        """A new token in every cluster of the entry: the old one stops working within ~10 s; the
        hub Secrets and host files are rewritten (a pod's mounted Secret follows within the
        kubelet's sync period, about a minute)."""
        return self.env.rotate_credentials(self.ref)

    def revoke(self) -> dict[str, Any]:
        """Delete the token (calls get 401) without writing a new one; `rotate()` restores."""
        return self.env.rotate_credentials(self.ref, revoke=True)

    def can_i(self, context: str, *, namespace: str = "default") -> str:
        """`kubectl auth can-i --list` as the entry's service account in that context's
        cluster and `namespace`."""
        return self.env.can_i(self.ref, context=context, namespace=namespace)[context]

    def __repr__(self) -> str:
        return f"YardCredentials({self.ref!r})"
