"""Read Argo Rollouts from the target clusters with a cluster-admin kubeconfig.

The kubeconfig is parsed here (no client library): for a context name it resolves the
cluster (``server``, ``certificate-authority-data`` / ``certificate-authority``,
``insecure-skip-tls-verify``) and the user (``token``, ``tokenFile``,
``client-certificate(-data)``/``client-key(-data)``). Context names are used exactly as
configured: a missing context is a :class:`KubeContextError` naming the ones that exist.

Calls (Kubernetes API, Argo Rollouts CRD ``argoproj.io/v1alpha1``):
  GET {server}/apis/argoproj.io/v1alpha1/namespaces/{ns}/rollouts
  GET {server}/apis/argoproj.io/v1alpha1/namespaces/{ns}/rollouts/{name}
"""

from __future__ import annotations

import base64
import os
import ssl
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from mockyard.standin.config import HttpConfig
from mockyard.standin.outbound import Sleep, body_of, call

ROLLOUTS = "/apis/argoproj.io/v1alpha1/namespaces/{ns}/rollouts"


class KubeError(RuntimeError):
    pass


class KubeContextError(KubeError):
    """The configured context (or what it points at) is not in the kubeconfig."""


@dataclass
class ClusterAccess:
    context: str
    server: str
    token: str | None = None
    verify: ssl.SSLContext | bool = True
    cert: tuple[str, str] | None = None
    namespace: str | None = None


@dataclass
class RolloutStatus:
    name: str
    namespace: str
    phase: str | None
    message: str | None
    current_step: int | None
    steps: int | None
    stable_hash: str | None
    canary_hash: str | None
    generation: str | None
    observed_generation: str | None
    aborted: bool
    healthy: bool
    """``phase == Healthy``, the controller has observed the latest spec, and the stable
    ReplicaSet is the current pod template (the rollout is fully promoted)."""

    def to_dict(self) -> dict[str, Any]:
        return dict(vars(self))


def rollout_status(obj: dict[str, Any]) -> RolloutStatus:
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    status = obj.get("status") or {}
    phase = status.get("phase")
    generation = meta.get("generation")
    observed = status.get("observedGeneration")
    stable, current = status.get("stableRS"), status.get("currentPodHash")
    steps = ((spec.get("strategy") or {}).get("canary") or {}).get("steps")
    observed_ok = observed is None or generation is None or str(observed) == str(generation)
    promoted = not stable or not current or stable == current
    return RolloutStatus(
        name=meta.get("name", ""),
        namespace=meta.get("namespace", ""),
        phase=phase,
        message=status.get("message"),
        current_step=status.get("currentStepIndex"),
        steps=len(steps) if isinstance(steps, list) else None,
        stable_hash=stable,
        canary_hash=current,
        generation=str(generation) if generation is not None else None,
        observed_generation=str(observed) if observed is not None else None,
        aborted=bool(status.get("abort")),
        healthy=phase == "Healthy" and observed_ok and promoted,
    )


@dataclass
class Kubeconfig:
    path: Path
    data: dict[str, Any]
    mtime: float
    _files: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> Kubeconfig:
        p = Path(path)
        try:
            text = p.read_text()
            mtime = p.stat().st_mtime
        except OSError as exc:
            raise KubeError(f"cannot read kubeconfig {p}: {exc.strerror or exc}") from exc
        try:
            data = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            raise KubeError(f"kubeconfig {p} is not valid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise KubeError(f"kubeconfig {p}: top level must be a mapping")
        return cls(p, data, mtime)

    def _named(self, kind: str, name: str) -> dict[str, Any] | None:
        for item in self.data.get(kind) or []:
            if isinstance(item, dict) and item.get("name") == name:
                return item
        return None

    def contexts(self) -> list[str]:
        return [str(c.get("name")) for c in self.data.get("contexts") or []
                if isinstance(c, dict)]

    def _file(self, label: str, b64data: str) -> str:
        if label not in self._files:
            fd, name = tempfile.mkstemp(prefix="standin-kube-", suffix=".pem")
            with os.fdopen(fd, "wb") as fh:
                fh.write(base64.b64decode(b64data))
            os.chmod(name, 0o600)
            self._files[label] = name
        return self._files[label]

    def _rel(self, value: str) -> str:
        p = Path(value)
        return str(p if p.is_absolute() else self.path.parent / p)

    def access(self, context: str) -> ClusterAccess:
        ctx = self._named("contexts", context)
        if ctx is None:
            raise KubeContextError(
                f"kube context {context!r} not found in kubeconfig {self.path} "
                f"(contexts: {', '.join(self.contexts()) or 'none'})")
        body = ctx.get("context") or {}
        cluster_name, user_name = body.get("cluster"), body.get("user")
        cluster = self._named("clusters", str(cluster_name))
        if cluster is None:
            raise KubeContextError(
                f"kube context {context!r} names cluster {cluster_name!r}, which is not in "
                f"kubeconfig {self.path}")
        c = cluster.get("cluster") or {}
        server = c.get("server")
        if not server:
            raise KubeContextError(f"cluster {cluster_name!r} of context {context!r} has no "
                                   "server")
        access = ClusterAccess(context=context, server=str(server).rstrip("/"),
                               namespace=body.get("namespace"))
        if c.get("insecure-skip-tls-verify"):
            access.verify = False
        elif c.get("certificate-authority-data"):
            pem = base64.b64decode(c["certificate-authority-data"]).decode()
            access.verify = ssl.create_default_context(cadata=pem)
        elif c.get("certificate-authority"):
            access.verify = ssl.create_default_context(cafile=self._rel(c["certificate-authority"]))
        if user_name is not None:
            user_entry = self._named("users", str(user_name))
            if user_entry is None:
                raise KubeContextError(
                    f"kube context {context!r} names user {user_name!r}, which is not in "
                    f"kubeconfig {self.path}")
            u = user_entry.get("user") or {}
            if u.get("token"):
                access.token = str(u["token"])
            elif u.get("tokenFile"):
                access.token = Path(self._rel(u["tokenFile"])).read_text().strip()
            cert = u.get("client-certificate-data")
            key = u.get("client-key-data")
            if cert and key:
                access.cert = (self._file(f"{user_name}.crt", cert),
                               self._file(f"{user_name}.key", key))
            elif u.get("client-certificate") and u.get("client-key"):
                access.cert = (self._rel(u["client-certificate"]), self._rel(u["client-key"]))
        return access

    def close(self) -> None:
        for name in self._files.values():
            try:
                os.unlink(name)
            except OSError:
                pass
        self._files.clear()


class KubeReader:
    """Reloads the kubeconfig when its file changes (a re-mounted Secret)."""

    def __init__(self, path: str | Path, http: HttpConfig, *, sleep: Sleep) -> None:
        self.path = Path(path)
        self.http = http
        self.sleep = sleep
        self._config: Kubeconfig | None = None
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._stale: list[httpx.AsyncClient] = []

    def config(self) -> Kubeconfig:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            mtime = -1.0
        if self._config is None or self._config.mtime != mtime:
            old = self._config
            self._config = Kubeconfig.load(self.path)
            if old is not None:
                old.close()
            self._clients_close_sync()
        return self._config

    def check(self, contexts: list[str]) -> dict[str, str | None]:
        """Per context: None when it resolves, else the error message."""
        out: dict[str, str | None] = {}
        for name in contexts:
            try:
                self.config().access(name)
                out[name] = None
            except KubeError as exc:
                out[name] = str(exc)
            except (OSError, ValueError, ssl.SSLError) as exc:
                out[name] = f"kube context {name!r}: {exc}"
        return out

    def _client(self, access: ClusterAccess) -> httpx.AsyncClient:
        client = self._clients.get(access.context)
        if client is None:
            headers = {"Accept": "application/json"}
            if access.token:
                headers["Authorization"] = f"Bearer {access.token}"
            client = httpx.AsyncClient(verify=access.verify, cert=access.cert, headers=headers)
            self._clients[access.context] = client
        return client

    async def rollouts(self, context: str, namespace: str,
                       names: list[str]) -> list[RolloutStatus]:
        try:
            access = self.config().access(context)
        except (OSError, ValueError, ssl.SSLError) as exc:
            if isinstance(exc, KubeError):
                raise
            raise KubeContextError(f"kube context {context!r}: {exc}") from exc
        client = self._client(access)
        base = access.server + ROLLOUTS.format(ns=namespace)
        objs: list[dict[str, Any]] = []
        if names:
            for name in names:
                resp = await call(client, f"kube:{context}", "GET", f"{base}/{name}", self.http,
                                  sleep=self.sleep)
                if resp.status_code == 404:
                    continue
                if resp.status_code != 200:
                    raise KubeError(f"{context}: GET rollout {namespace}/{name} answered "
                                    f"{resp.status_code}: {body_of(resp)}")
                objs.append(resp.json())
        else:
            resp = await call(client, f"kube:{context}", "GET", base, self.http,
                              sleep=self.sleep)
            if resp.status_code != 200:
                raise KubeError(f"{context}: GET rollouts in {namespace} answered "
                                f"{resp.status_code}: {body_of(resp)}")
            objs = list(resp.json().get("items") or [])
        return [rollout_status(o) for o in objs]

    def _clients_close_sync(self) -> None:
        # Clients belong to the old kubeconfig; they are closed lazily by aclose().
        self._stale.extend(self._clients.values())
        self._clients = {}

    async def aclose(self) -> None:
        for client in [*self._clients.values(), *self._stale]:
            await client.aclose()
        self._clients.clear()
        self._stale = []
        if self._config is not None:
            self._config.close()
