"""What the laptop process gets from the pod it replaces (`mockyard dev`): pure functions.

* **Variables**: what the Deployment declares for the container (`env`, `envFrom`; values from
  ConfigMaps, Secrets, the downward API and resources resolved; `$(VAR)` expanded as the
  kubelet does), the Service variables the kubelet injects (`KUBERNETES_SERVICE_HOST`, ...,
  and the namespace's Services unless `enableServiceLinks: false`). Not the image's own `ENV`
  (`PATH`, `PYTHON_VERSION`, ...): they describe the image, not the laptop.
* **Files**: every ConfigMap, Secret, projected and downward-API volume the container mounts,
  written under `<session>/files/<mount path>` byte for byte (a kubeconfig keeps its context
  names and in-cluster server names: they resolve through the bridge); `emptyDir` becomes an
  empty folder; other volume types are listed as not available.
* **Paths**: a variable (or command argument) whose value is a path under a mount point is
  rewritten to the local copy; the other mount points are listed for the developer.
"""

from __future__ import annotations

import base64
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ENV_NAME = re.compile(r"^[-._a-zA-Z][-._a-zA-Z0-9]*$")
_REF = re.compile(r"\$\$|\$\(([-._a-zA-Z][-._a-zA-Z0-9]*)\)")
LAPTOP_OWNED = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "PWD", "PYTHONHOME",
                "VIRTUAL_ENV", "TERM", "PYTHONPATH")
"""Variables a Deployment may declare that would break the laptop's own tools: kept as they are
on the laptop (and reported)."""


@dataclass
class PodContext:
    """Values the downward API reads: the bridge Pod's (the pod that stands for the app)."""

    name: str
    namespace: str
    uid: str = ""
    pod_ip: str = ""
    host_ip: str = ""
    node_name: str = ""
    service_account: str = "default"
    labels: dict[str, str] = field(default_factory=dict)
    annotations: dict[str, str] = field(default_factory=dict)


@dataclass
class Sources:
    """The objects the container references, fetched from the cluster."""

    configmaps: dict[str, dict[str, Any]] = field(default_factory=dict)
    secrets: dict[str, dict[str, Any]] = field(default_factory=dict)
    services: list[dict[str, Any]] = field(default_factory=list)
    """The namespace's Services (for the Service variables)."""
    kubernetes: tuple[str, int] | None = None
    """The `kubernetes` Service's cluster IP and port."""
    root_ca: str | None = None
    """`kube-root-ca.crt` of the namespace (service-account folder)."""
    sa_token: str | None = None


@dataclass
class Mount:
    path: str
    """Mount path in the pod."""
    kind: str
    """configMap NAME, secret NAME, projected, downwardAPI, emptyDir, serviceAccount, or the
    volume type that is not available."""
    local: Path | None
    """Local copy (relative to the session folder), None when not available."""
    note: str = ""


@dataclass
class Materialised:
    env: dict[str, str] = field(default_factory=dict)
    origin: dict[str, str] = field(default_factory=dict)
    """Variable -> where it came from (`literal`, `configmap x`, `secret y`, ...)."""
    files: dict[str, tuple[bytes, int]] = field(default_factory=dict)
    """Relative path below `files/` -> (content, mode)."""
    dirs: list[str] = field(default_factory=list)
    mounts: list[Mount] = field(default_factory=list)
    rewritten: dict[str, tuple[str, str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    laptop_kept: dict[str, str] = field(default_factory=dict)
    """Variables the Deployment declares that stay as they are on the laptop."""
    sa_mounted: bool = False


# ----------------------------------------------------------------------------- values


def _decoded(secret: Mapping[str, Any]) -> dict[str, bytes]:
    out = {k: base64.b64decode(v) for k, v in (secret.get("data") or {}).items()}
    for k, v in (secret.get("stringData") or {}).items():
        out[k] = str(v).encode()
    return out


def _cm_data(cm: Mapping[str, Any]) -> dict[str, bytes]:
    out = {k: str(v).encode() for k, v in (cm.get("data") or {}).items()}
    for k, v in (cm.get("binaryData") or {}).items():
        out[k] = base64.b64decode(v)
    return out


def _field(ctx: PodContext, path: str) -> str | None:
    simple = {"metadata.name": ctx.name, "metadata.namespace": ctx.namespace,
              "metadata.uid": ctx.uid, "status.podIP": ctx.pod_ip, "status.podIPs": ctx.pod_ip,
              "status.hostIP": ctx.host_ip, "status.hostIPs": ctx.host_ip,
              "spec.nodeName": ctx.node_name, "spec.serviceAccountName": ctx.service_account}
    if path in simple:
        return simple[path]
    m = re.match(r"^metadata\.(labels|annotations)\['(.+)'\]$", path)
    if m:
        src = ctx.labels if m.group(1) == "labels" else ctx.annotations
        return src.get(m.group(2), "")
    if path in ("metadata.labels", "metadata.annotations"):
        src = ctx.labels if path == "metadata.labels" else ctx.annotations
        return "\n".join(f'{k}="{v}"' for k, v in sorted(src.items()))
    return None


_SUFFIX = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "k": 10**3, "M": 10**6,
           "G": 10**9, "T": 10**12, "m": 1e-3}


def _quantity(q: str) -> float:
    q = str(q).strip()
    for suffix in sorted(_SUFFIX, key=len, reverse=True):
        if q.endswith(suffix) and q[: -len(suffix)].replace(".", "", 1).isdigit():
            return float(q[: -len(suffix)]) * _SUFFIX[suffix]
    return float(q)


def _resource(container: Mapping[str, Any], ref: Mapping[str, Any]) -> str | None:
    res = container.get("resources") or {}
    kind, _, what = str(ref.get("resource", "")).partition(".")
    value = (res.get(kind) or {}).get(what)
    if value is None and kind == "requests":
        value = (res.get("limits") or {}).get(what)
    if value is None:
        return None  # the node's allocatable in a pod: not known here
    divisor = _quantity(str(ref.get("divisor") or ("1" if what == "cpu" else "1")))
    return str(math.ceil(_quantity(str(value)) / divisor))


def expand(value: str, env: Mapping[str, str]) -> str:
    """`$(VAR)` -> its value when defined (else left as is); `$$` -> `$` (the kubelet's rule)."""
    def sub(m: re.Match[str]) -> str:
        if m.group(0) == "$$":
            return "$"
        return env.get(m.group(1), m.group(0))
    return _REF.sub(sub, value)


def service_env(services: Sequence[Mapping[str, Any]],
                kubernetes: tuple[str, int] | None, *, links: bool) -> dict[str, str]:
    """The variables the kubelet injects for Services (docker-links style)."""
    out: dict[str, str] = {}

    def add(name: str, ip: str, ports: Sequence[Mapping[str, Any]]) -> None:
        if not ports:
            return
        prefix = name.upper().replace("-", "_")
        first = ports[0]
        out[f"{prefix}_SERVICE_HOST"] = ip
        out[f"{prefix}_SERVICE_PORT"] = str(first["port"])
        proto0 = str(first.get("protocol") or "TCP").lower()
        out[f"{prefix}_PORT"] = f"{proto0}://{ip}:{first['port']}"
        for p in ports:
            proto = str(p.get("protocol") or "TCP")
            if p.get("name"):
                out[f"{prefix}_SERVICE_PORT_{str(p['name']).upper().replace('-', '_')}"] = \
                    str(p["port"])
            base = f"{prefix}_PORT_{p['port']}_{proto}"
            out[base] = f"{proto.lower()}://{ip}:{p['port']}"
            out[f"{base}_PROTO"] = proto.lower()
            out[f"{base}_PORT"] = str(p["port"])
            out[f"{base}_ADDR"] = ip

    if links:
        for s in services:
            spec = s.get("spec") or {}
            ip = spec.get("clusterIP")
            if not ip or ip == "None" or spec.get("type") == "ExternalName":
                continue
            add(str((s.get("metadata") or {}).get("name")), ip, spec.get("ports") or [])
    if kubernetes is not None:
        ip, port = kubernetes
        add("kubernetes", ip, [{"name": "https", "port": port, "protocol": "TCP"}])
    return out


def container_env(container: Mapping[str, Any], spec: Mapping[str, Any], src: Sources,
                  ctx: PodContext, out: Materialised) -> None:
    """Fill `out.env`/`out.origin` with what the container gets (in the kubelet's order:
    Service variables, then envFrom, then env, later entries winning)."""
    env: dict[str, str] = {}
    origin: dict[str, str] = {}
    links = spec.get("enableServiceLinks", True) is not False
    for k, v in service_env(src.services, src.kubernetes, links=links).items():
        env[k], origin[k] = v, "service variable"
    for ef in container.get("envFrom") or []:
        prefix = ef.get("prefix") or ""
        if ef.get("configMapRef"):
            ref = ef["configMapRef"]
            data = src.configmaps.get(ref.get("name"))
            what = f"configmap {ref.get('name')}"
            values = _cm_data(data) if data is not None else None
        elif ef.get("secretRef"):
            ref = ef["secretRef"]
            data = src.secrets.get(ref.get("name"))
            what = f"secret {ref.get('name')}"
            values = _decoded(data) if data is not None else None
        else:
            continue
        if values is None:
            if not ref.get("optional"):
                out.warnings.append(f"envFrom {what} does not exist (the pod would not start)")
            continue
        for k, b in values.items():
            name = prefix + k
            if not _ENV_NAME.match(name):
                out.warnings.append(f"envFrom {what}: key {k!r} is not a valid variable name "
                                    "(skipped, as in the pod)")
                continue
            env[name], origin[name] = b.decode(errors="replace"), what
    for e in container.get("env") or []:
        name = str(e.get("name"))
        if "value" in e or "valueFrom" not in e:
            env[name], origin[name] = expand(str(e.get("value") or ""), env), "literal"
            continue
        vf = e["valueFrom"] or {}
        value: str | None = None
        if vf.get("configMapKeyRef"):
            ref = vf["configMapKeyRef"]
            data = src.configmaps.get(ref.get("name"))
            what = f"configmap {ref.get('name')} key {ref.get('key')}"
            raw = _cm_data(data).get(ref.get("key")) if data is not None else None
            value = raw.decode(errors="replace") if raw is not None else None
            if value is None and not ref.get("optional"):
                out.warnings.append(f"{name}: {what} does not exist (the pod would not start)")
        elif vf.get("secretKeyRef"):
            ref = vf["secretKeyRef"]
            data = src.secrets.get(ref.get("name"))
            what = f"secret {ref.get('name')} key {ref.get('key')}"
            raw = _decoded(data).get(ref.get("key")) if data is not None else None
            value = raw.decode(errors="replace") if raw is not None else None
            if value is None and not ref.get("optional"):
                out.warnings.append(f"{name}: {what} does not exist (the pod would not start)")
        elif vf.get("fieldRef"):
            path = str(vf["fieldRef"].get("fieldPath"))
            what = f"field {path} (of the bridge pod)"
            value = _field(ctx, path)
            if value is None:
                out.warnings.append(f"{name}: field {path} is not known here (not set)")
        elif vf.get("resourceFieldRef"):
            what = f"resource {vf['resourceFieldRef'].get('resource')}"
            value = _resource(container, vf["resourceFieldRef"])
            if value is None:
                out.warnings.append(f"{name}: {what} has no limit in the pod spec (not set)")
        else:
            continue
        if value is not None:
            env[name], origin[name] = value, what
    for k in list(env):
        if k in LAPTOP_OWNED:
            out.laptop_kept[k] = env.pop(k)
            origin.pop(k, None)
    out.env.update(env)
    out.origin.update(origin)


# ----------------------------------------------------------------------------- files


def _rel(path: str) -> str:
    return path.strip("/")


def _items(data: Mapping[str, bytes], items: Sequence[Mapping[str, Any]] | None,
           default_mode: int) -> dict[str, tuple[bytes, int]]:
    if not items:
        return {k: (v, default_mode) for k, v in data.items()}
    out = {}
    for it in items:
        if it.get("key") in data:
            out[str(it["path"])] = (data[it["key"]], int(it.get("mode") or default_mode))
    return out


def _volume_files(vol: Mapping[str, Any], container: Mapping[str, Any], src: Sources,
                  ctx: PodContext, out: Materialised) -> tuple[dict[str, tuple[bytes, int]],
                                                                str] | None:
    """(file path inside the volume -> (content, mode), description), or None when the volume
    type cannot be reproduced on the laptop."""
    if "configMap" in vol:
        ref = vol["configMap"]
        data = src.configmaps.get(ref.get("name"))
        what = f"configMap {ref.get('name')}"
        if data is None:
            if not ref.get("optional"):
                out.warnings.append(f"volume {vol.get('name')}: {what} does not exist")
            return {}, what
        return _items(_cm_data(data), ref.get("items"), int(ref.get("defaultMode") or 0o644)), \
            what
    if "secret" in vol:
        ref = vol["secret"]
        sname = ref.get("secretName") or ref.get("name")  # projected sources say `name`
        data = src.secrets.get(sname)
        what = f"secret {sname}"
        if data is None:
            if not ref.get("optional"):
                out.warnings.append(f"volume {vol.get('name')}: {what} does not exist")
            return {}, what
        return _items(_decoded(data), ref.get("items"), int(ref.get("defaultMode") or 0o644)), \
            what
    if "downwardAPI" in vol:
        files = {}
        for it in vol["downwardAPI"].get("items") or []:
            v = (_field(ctx, it["fieldRef"]["fieldPath"]) if it.get("fieldRef")
                 else _resource(container, it.get("resourceFieldRef") or {}))
            if v is not None:
                files[str(it["path"])] = (v.encode(), 0o644)
        return files, "downwardAPI"
    if "projected" in vol:
        files = {}
        parts = []
        for s in vol["projected"].get("sources") or []:
            if "serviceAccountToken" in s:
                parts.append("serviceAccountToken")
                if src.sa_token is not None:
                    files[str(s["serviceAccountToken"].get("path", "token"))] = (
                        src.sa_token.encode(), 0o600)
                continue
            sub = _volume_files(s, container, src, ctx, out)
            if sub:
                files.update(sub[0])
                parts.append(sub[1])
        return files, "projected (" + ", ".join(parts) + ")"
    if "emptyDir" in vol:
        return {}, "emptyDir"
    return None


def container_files(container: Mapping[str, Any], spec: Mapping[str, Any], src: Sources,
                    ctx: PodContext, out: Materialised) -> None:
    """Fill `out.files`/`out.mounts` for the container's volume mounts (and the service-account
    folder the kubelet would mount)."""
    volumes = {v.get("name"): v for v in spec.get("volumes") or []}
    mounted_paths = set()
    for vm in container.get("volumeMounts") or []:
        path = str(vm.get("mountPath"))
        mounted_paths.add(path.rstrip("/"))
        vol = volumes.get(vm.get("name"))
        if vol is None:
            continue
        got = _volume_files(vol, container, src, ctx, out)
        if got is None:
            kind = next((k for k in vol if k != "name"), "?")
            out.mounts.append(Mount(path, kind, None, "not available on the laptop"))
            continue
        files, what = got
        sub = vm.get("subPath")
        if sub:
            if sub in files:
                out.files[_rel(path)] = files[sub]
            elif what == "emptyDir":
                out.dirs.append(_rel(path))
            out.mounts.append(Mount(path, what, Path("files") / _rel(path), "subPath " + sub))
            continue
        for rel, content in files.items():
            out.files[f"{_rel(path)}/{rel}"] = content
        out.dirs.append(_rel(path))
        out.mounts.append(Mount(path, what, Path("files") / _rel(path)))
    automount = spec.get("automountServiceAccountToken", True) is not False
    if automount and SA_PATH not in mounted_paths:
        out.sa_mounted = True
        files = {}
        if src.root_ca is not None:
            files["ca.crt"] = (src.root_ca.encode(), 0o644)
        files["namespace"] = (ctx.namespace.encode(), 0o644)
        if src.sa_token is not None:
            files["token"] = (src.sa_token.encode(), 0o600)
        for rel, content in files.items():
            out.files[f"{_rel(SA_PATH)}/{rel}"] = content
        out.dirs.append(_rel(SA_PATH))
        note = ("token from --service-account-token (short-lived)" if src.sa_token is not None
                else "no token: the laptop process has no pod identity "
                     "(--service-account-token gets one)")
        out.mounts.append(Mount(SA_PATH, f"serviceAccount {ctx.service_account}",
                                Path("files") / _rel(SA_PATH), note))


SA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount"


# ----------------------------------------------------------------------------- paths


def _local_for(value: str, mounts: Sequence[Mount], root: Path) -> str | None:
    if not value.startswith("/"):
        return None
    best: Mount | None = None
    for m in mounts:
        if m.local is None:
            continue
        mp = m.path.rstrip("/") or "/"
        if value == mp or value.startswith(mp + "/"):
            if best is None or len(mp) > len(best.path.rstrip("/")):
                best = m
    if best is None:
        return None
    assert best.local is not None
    rest = value[len(best.path.rstrip("/")):]
    return str(root / best.local) + rest


def rewrite_value(value: str, mounts: Sequence[Mount], root: Path) -> str | None:
    """The value with mounted paths replaced by their local copies (a single path, or a
    `:`-separated list of paths), or None when nothing changes."""
    parts = value.split(os.pathsep) if os.pathsep in value else [value]
    if not all(p.startswith("/") for p in parts):
        return None
    new = [_local_for(p, mounts, root) or p for p in parts]
    return os.pathsep.join(new) if new != parts else None


def rewrite_env(out: Materialised, root: Path) -> None:
    for k, v in list(out.env.items()):
        new = rewrite_value(v, out.mounts, root)
        if new is not None:
            out.rewritten[k] = (v, new)
            out.env[k] = new


def rewrite_args(argv: Sequence[str], mounts: Sequence[Mount], root: Path
                 ) -> tuple[list[str], list[tuple[str, str]]]:
    """Command arguments naming a mounted path (`/etc/x/y`, `--opt=/etc/x/y`) -> local copies."""
    out, changed = [], []
    for a in argv:
        head, eq, tail = a.partition("=")
        if eq and head.startswith("-"):
            new = rewrite_value(tail, mounts, root)
            new = f"{head}={new}" if new is not None else None
        else:
            new = rewrite_value(a, mounts, root)
        if new is not None and new != a:
            changed.append((a, new))
            out.append(new)
        else:
            out.append(a)
    return out, changed


def materialise(container: Mapping[str, Any], spec: Mapping[str, Any], src: Sources,
                ctx: PodContext, root: Path) -> Materialised:
    """Variables and files of `container`, paths rewritten to `root/files/...`."""
    out = Materialised()
    container_env(container, spec, src, ctx, out)
    container_files(container, spec, src, ctx, out)
    rewrite_env(out, root)
    return out


CA_CONFIGMAP = "mockyard-ca"
"""The environment CA's ConfigMap (cluster/env_ca.py); its laptop copy holds laptop trust."""


def laptop_ca(src: Sources, ca_pem: str, bundle: str) -> Sources:
    """`src` with ConfigMap `mockyard-ca` holding what this machine trusts: `ca.pem` (the
    environment CA, the same) and `ca-bundle.pem` = `bundle`, this machine's trust plus the CA
    (serve/localenv.py `ca_env`), not the cluster's certifi-based bundle. A variable or argument
    naming `/etc/.../ca-bundle.pem` under its mount is then rewritten to that local copy as
    for any ConfigMap (docs/dev-bridge.md, "The process environment")."""
    if CA_CONFIGMAP not in src.configmaps:
        return src
    from dataclasses import replace

    cm = {**src.configmaps[CA_CONFIGMAP], "data": {"ca.pem": ca_pem, "ca-bundle.pem": bundle}}
    cm.pop("binaryData", None)
    return replace(src, configmaps={**src.configmaps, CA_CONFIGMAP: cm})


def mark_laptop_ca(m: Materialised) -> None:
    """Say on the mounted-files lines that the `mockyard-ca` copy is the laptop's trust."""
    for mt in m.mounts:
        if mt.local is not None and f"configMap {CA_CONFIGMAP}" in mt.kind:
            mt.note = "; ".join(filter(None, [mt.note, "ca-bundle.pem: this machine's trust "
                                              "plus the environment CA"]))


def write_files(root: Path, m: Materialised) -> None:
    """Write `files/` below `root`: folders 0700, files 0600 (whatever the pod's modes: they
    hold Secrets and only this user needs them)."""
    base = root / "files"
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(base, 0o700)
    for d in m.dirs:
        p = base / d
        p.mkdir(parents=True, exist_ok=True)
    for rel, (content, _mode) in m.files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp, p)
    for dirpath, _dirs, _files in os.walk(base):
        os.chmod(dirpath, 0o700)
